#!/usr/bin/env python3

"""Build release tarballs of Joplin Server from its Docker Hub images.

Settings are in config.toml.  Only the Python standard library (3.11 or newer)
is needed, plus these commands: curl, tar and xz, unshare for make-one,
make-all-local and test-local, and sudo, gh and git for make-all-github.

Images are downloaded and extracted by docker-image-extract.sh.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.toml"
EXTRACT_SCRIPT = HERE / "docker-image-extract.sh"
# One line per finished version.  Only the github log is committed.
GITHUB_LOG = HERE / "make-all-github.log"
LOCAL_LOG = HERE / "make-all-local.log"

# The folders that config.toml must set, by command.
CONFIG_FOLDERS = {
    "make-one": ["work_dir"],
    "make-all-github": ["work_dir", "dist_dir"],
    "make-all-local": ["work_dir", "dist_dir"],
    "test-local": ["work_dir", "dist_dir"],
    "extract-image": ["out_dir"],
}

# What archive_name in config.toml may look like.  Old tarballs are deleted by
# this name with a * for the version, so it must not match unrelated files.
ARCHIVE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\{version\}[A-Za-z0-9._-]*\.tar\.xz")

# Relative to the current directory, like the tarballs.  See enter_work_dir().
EXTRACT = Path("joplin-extract")
TARGET = EXTRACT / "home/joplin"

IMAGE = "joplin/server"
HUB_URL = "https://hub.docker.com/v2/repositories"

RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


class BuildError(Exception):
    """A failure that is explained by its message alone."""


class LogError(BuildError):
    """A version was released, but its log line didn't reach github."""


# --- helpers ---------------------------------------------------------------


def http_open(url, retries=3):
    """Open a URL, retrying transient errors with an increasing delay."""
    request = urllib.request.Request(url, headers={"User-Agent": "southof-joplin-server"})
    for attempt in range(retries + 1):
        try:
            return urllib.request.urlopen(request, timeout=60)
        except OSError as err:  # includes HTTPError, URLError and timeouts
            status = getattr(err, "code", None)
            transient = status is None or status in RETRY_STATUSES
            if attempt == retries or not transient:
                raise BuildError(f"Failed to fetch {url}: {err}") from err
        time.sleep(2**attempt)


def http_json(url):
    with http_open(url) as response:
        return json.load(response)


def remove(path):
    """Like rm -rf, but also copes with read-only directories."""
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        path.chmod(path.stat().st_mode | 0o700)
        for root, dirs, _ in os.walk(path):
            for name in dirs:
                sub = Path(root, name)
                if not sub.is_symlink():
                    sub.chmod(sub.stat().st_mode | 0o700)
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def enter_work_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    os.chdir(path)


def archive_name(template, version):
    return template.replace("{version}", version)


def remove_tarballs(folder, template):
    for old in folder.glob(archive_name(template, "*")):
        remove(old)


def move_to_dist(archive, dist):
    """Move a tarball to dist, which can be on another disk."""
    # Renamed when complete, so a partial tarball never looks finished.
    partial = dist / f"{archive.name}.partial"
    try:
        shutil.move(archive, partial)
        partial.replace(dist / archive.name)
    finally:
        partial.unlink(missing_ok=True)


def version_key(version):
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", version):
        raise BuildError(f"Not a version number: {version}")
    return tuple(int(part) for part in version.split("."))


def load_config():
    """Read config.toml, refusing anything missing, misspelled or malformed.

    Folders are returned as absolute paths.
    """
    try:
        with CONFIG.open("rb") as file:
            config = tomllib.load(file)
    except (OSError, ValueError) as err:
        raise BuildError(f"Can't read {CONFIG}: {err}") from err

    def check_names(where, found, expected):
        if missing := sorted(set(expected) - set(found)):
            raise BuildError(f"Missing from {where}: {', '.join(missing)}")
        if unknown := sorted(set(found) - set(expected)):
            raise BuildError(f"Unknown settings in {where}: {', '.join(unknown)}")

    check_names(CONFIG, config, ["min_ver", "archive_name", *CONFIG_FOLDERS])
    if not isinstance(config["min_ver"], str):
        raise BuildError(f'{CONFIG} needs a quoted version, like min_ver = "3.0.0"')
    version_key(config["min_ver"])  # complains if it isn't a version

    template = config["archive_name"]
    if not isinstance(template, str) or not ARCHIVE_NAME.fullmatch(template):
        raise BuildError(
            f'archive_name in {CONFIG} must be like "southof-joplin-{{version}}.tar.xz": '
            "some text, {version} once, and .tar.xz at the end, using only "
            "letters, digits, dots, dashes and underscores"
        )

    for command, names in CONFIG_FOLDERS.items():
        section = config[command]
        if not isinstance(section, dict):
            raise BuildError(f"{command} must be a [{command}] section in {CONFIG}")
        check_names(f"[{command}] in {CONFIG}", section, names)
        for name in names:
            if not isinstance(section[name], str) or not section[name].strip():
                raise BuildError(f"[{command}] {name} in {CONFIG} must be a quoted folder name")
            section[name] = (HERE / Path(section[name]).expanduser()).resolve()
    return config


# --- build steps -----------------------------------------------------------


def extract_image(image, out_dir, platform=None):
    """Pull an image from Docker Hub and extract all of its files."""
    options = ["-o", str(out_dir)]
    if platform:
        options += ["-p", platform]
    # pipefail so that a failed layer download is noticed
    command = ["bash", "-o", "pipefail", str(EXTRACT_SCRIPT), *options, image]
    if subprocess.run(command).returncode != 0:
        raise BuildError(f"Failed to extract image: {image}")


def fetch_version(tag, expected):
    """Extract a joplin/server image and check that it is what we expect."""
    if EXTRACT.is_dir():
        raise BuildError(f"Extract directory already exists: {EXTRACT.resolve()}")

    extract_image(f"{IMAGE}:{tag}", EXTRACT)

    server = TARGET / "packages/server"
    for path in (TARGET, TARGET / "packages", server, server / "dist"):
        if not path.is_dir():
            raise BuildError(f"Missing directory: {path}")
    for path in (server / "dist/app.js", server / "package.json"):
        if not path.is_file():
            raise BuildError(f"Missing file: {path}")

    package = json.loads((server / "package.json").read_text(encoding="utf-8"))
    version = package.get("version")
    if package.get("name") != "@joplin/server":
        raise BuildError("Joplin server name is not expected.")
    if version != expected:
        raise BuildError(f"Joplin version is not expected: {version}, wanted {expected}")

    print(f"== Joplin server version discovered: {version}")


def sudo_chroot():
    return ["sudo", "chroot", f"--userspec={os.getuid()}:{os.getgid()}"]


def rootless_chroot():
    """Check that chroot works here without root. Returns the command for it."""
    # chroot is in sbin, which isn't in every user's PATH
    os.environ["PATH"] = os.environ.get("PATH", os.defpath) + ":/usr/sbin:/sbin"
    # Nothing here talks to github, so don't hand credentials to the image.
    os.environ.pop("GH_TOKEN", None)
    os.environ.pop("GITHUB_TOKEN", None)

    for command in ("tar", "xz", "unshare", "chroot"):
        if not shutil.which(command):
            raise BuildError(f"Missing command: {command}")
    if subprocess.run(["unshare", "-r", "true"]).returncode != 0:
        raise BuildError("This system doesn't allow unprivileged user namespaces.")

    # A user namespace allows chroot without root.
    return ["unshare", "-r", "chroot"]


def make_artifact(version, template, chroot=None):
    """Check the extracted files and pack them. Returns the tarball's path."""
    archive = Path(archive_name(template, version))
    stage = EXTRACT / "stage"

    # Stage exactly what will ship, outside of /home/joplin so that node can't
    # find anything we forgot to include by searching the parent directories.
    (stage / "joplin").mkdir(parents=True, exist_ok=True)
    (TARGET / "packages").rename(stage / "joplin/packages")

    # Newer images hoist shared dependencies into a top level node_modules.
    if (TARGET / "node_modules").is_dir():
        (TARGET / "node_modules").rename(stage / "joplin/node_modules")

    # Load what the server loads, from the staged copy, using the image's own
    # node and system libraries.  If the image layout changes again, fail here
    # instead of publishing a broken artifact.
    shutil.copy(HERE / "check-artifact.js", stage)

    print("== Checking that the staged files load")
    check = [str(EXTRACT), "/usr/local/bin/node", "/stage/check-artifact.js"]
    if subprocess.run((chroot or sudo_chroot()) + check).returncode != 0:
        raise BuildError("Staged files failed to load, not building an artifact.")

    print(f"== Building compressed tar for server version: {version}")
    # -T0 compresses on all cores
    env = {**os.environ, "XZ_OPT": os.environ.get("XZ_OPT") or "-T0"}
    subprocess.run(
        ["tar", "-C", str(stage), "-cJf", str(archive), "joplin"], env=env, check=True
    )
    return archive


# --- releasing -------------------------------------------------------------


def hub_versions():
    """Every version on Docker Hub, oldest first, as (version, tag) pairs."""
    tags = []
    url = f"{HUB_URL}/{IMAGE}/tags?page_size=100"
    while url:
        page = http_json(url)
        tags += [
            result["name"]
            for result in page["results"]
            if any(
                image.get("architecture") == "amd64" and image.get("os") == "linux"
                for image in result["images"]
            )
        ]
        url = page.get("next")

    # Only full versions are used, which skips moving tags such as "3.7" and
    # "latest".  When a version has several tags, the first one sorted wins.
    versions = {}
    for tag in sorted(tags):
        match = re.fullmatch(r"(?:amd64-|v)?([0-9]+\.[0-9]+\.[0-9]+)(?:-beta)?", tag)
        if match:
            versions.setdefault(match[1], tag)

    if not versions:
        raise BuildError("No versions found on Docker Hub.")
    return sorted(versions.items(), key=lambda item: version_key(item[0]))


def write_log(path, message):
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with path.open("a", encoding="utf-8") as file:
        file.write(f"{timestamp} {message}\n")


def log_release(version):
    """Add a line to the github log, then commit and push it."""

    def git(*args, check=True):
        return subprocess.run(["git", "-C", str(HERE), *args], check=check).returncode

    message = f"release {version} done"
    try:
        write_log(GITHUB_LOG, message)
        git("add", "--", GITHUB_LOG.name)
        # Naming the file leaves out anything else that is staged.
        git("commit", "--quiet", "-m", message, "--", GITHUB_LOG.name)
        # Builds take a while, so the branch can have moved since the checkout.
        if git("push", "--quiet", check=False) != 0:
            git("pull", "--quiet", "--rebase", "--autostash")
            git("push", "--quiet")
    except (OSError, subprocess.CalledProcessError) as err:
        raise LogError(str(err)) from err


def build_missing(versions, released, min_ver, template, publish, chroot=None):
    """Build and publish what isn't released yet.

    Returns the versions that failed, or that were released but not logged.

    publish is called with the version, its docker tag, the tarball, and
    whether it is the latest version.
    """
    oldest = version_key(min_ver)
    latest = versions[-1][0]
    todo = [
        (version, tag)
        for version, tag in versions
        if f"v{version}" not in released and version_key(version) >= oldest
    ]
    if not todo:
        print(f"Nothing to do, every version from {min_ver} up is done.")

    failed = []
    unlogged = []
    for version, tag in todo:
        print(f"== Building {version} from {IMAGE}:{tag}")

        # Each image is several GB, so only keep one around at a time.
        remove(EXTRACT)
        remove_tarballs(Path(), template)

        try:
            fetch_version(tag, version)
            archive = make_artifact(version, template, chroot)
            publish(version, tag, archive, version == latest)
        except LogError as err:
            print(f"{type(err).__name__}: {err}")
            print(f"== Released {version}, but could not log it")
            unlogged.append(version)
        except Exception as err:  # one bad version must not block the others
            print(f"{type(err).__name__}: {err}")
            print(f"== FAILED {version}")
            failed.append(version)
        else:
            print(f"== Finished {version}")
            # A push that works also delivers the lines of earlier versions.
            unlogged.clear()

    if failed:
        print(f"Failed versions: {' '.join(failed)}")
    if unlogged:
        print(f"Released but not logged: {' '.join(unlogged)}")
    return failed + unlogged


# --- subcommands -----------------------------------------------------------


def cmd_pre_reqs(args):
    sudo = [] if os.getuid() == 0 else ["sudo"]
    subprocess.run([*sudo, "apt", "update"])
    subprocess.run([*sudo, "apt", "install", "--yes", "curl", "xz-utils"], check=True)


def cmd_extract_image(args):
    out_dir = args.out_dir or load_config()["extract-image"]["out_dir"]
    extract_image(args.image, out_dir, args.platform)


def cmd_make_one(args):
    config = load_config()
    chroot = rootless_chroot()
    tag = dict(hub_versions()).get(args.version)
    if not tag:
        raise BuildError(f"Version not found on Docker Hub: {args.version}")
    enter_work_dir(config["make-one"]["work_dir"])
    remove(EXTRACT)
    fetch_version(tag, args.version)
    archive = make_artifact(args.version, config["archive_name"], chroot)
    print(f"== Built {archive.resolve()}")


def cmd_make_all_github(args):
    config = load_config()
    commit = os.environ.get("GITHUB_SHA")
    if not commit:
        raise BuildError("GITHUB_SHA is not set.")
    dist = config["make-all-github"]["dist_dir"]
    dist.mkdir(parents=True, exist_ok=True)
    enter_work_dir(config["make-all-github"]["work_dir"])

    def publish(version, tag, archive, is_latest):
        move_to_dist(archive, dist)
        tarball = dist / archive.name
        try:
            subprocess.run(
                [
                    "gh", "release", "create", f"v{version}", str(tarball),
                    "--target", commit,
                    "--title", f"v{version}",
                    "--notes", f"Built from {IMAGE}:{tag}",
                    f"--latest={str(is_latest).lower()}",
                ],
                check=True,
                cwd=HERE,  # gh finds the repository from the folder it runs in
            )  # fmt: skip
        finally:
            tarball.unlink()  # github has it now, or the next run builds it again
        log_release(version)

    versions = hub_versions()
    listing = subprocess.run(
        ["gh", "release", "list", "--exclude-drafts", "--limit", "1000", "--json", "tagName"],
        check=True,
        cwd=HERE,
        stdout=subprocess.PIPE,
    ).stdout
    released = {release["tagName"] for release in json.loads(listing)}

    failed = build_missing(
        versions, released, config["min_ver"], config["archive_name"], publish
    )
    return 1 if failed else 0


def build_local(folders, versions, done, min_ver, template, log=None):
    """Like make-all-github, but without root, and with dist_dir in place of github.

    Returns the tarballs built, and the versions that failed.
    """
    chroot = rootless_chroot()
    work, dist = folders["work_dir"], folders["dist_dir"]
    built = []

    def publish(version, tag, archive, is_latest):
        move_to_dist(archive, dist)
        built.append(dist / archive.name)
        if log:
            write_log(log, f"build {version} done")

    # Clean up when killed too, not only on errors and ctrl-c.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda num, frame: sys.exit(128 + num))

    try:
        dist.mkdir(parents=True, exist_ok=True)
        enter_work_dir(work)
        failed = build_missing(versions, done, min_ver, template, publish, chroot)
    finally:
        os.chdir(HERE)
        remove(work / EXTRACT)
        remove_tarballs(work, template)
        if work.is_dir() and not any(work.iterdir()):
            work.rmdir()

    if built:
        print("Built in this run:")
        for path in built:
            print(f"{path.stat().st_size / 1024**2:8.1f} MiB  {path}")
    return built, failed


def cmd_make_all_local(args):
    config = load_config()
    folders = config["make-all-local"]
    template = config["archive_name"]
    versions = hub_versions()
    done = {
        f"v{version}"
        for version, _ in versions
        if (folders["dist_dir"] / archive_name(template, version)).is_file()
    }
    _, failed = build_local(folders, versions, done, config["min_ver"], template, LOCAL_LOG)
    return 1 if failed else 0


def cmd_test_local(args):
    if args.min_version and not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.min_version):
        raise BuildError(f"Not a full version number: {args.min_version}")
    config = load_config()
    folders, template = config["test-local"], config["archive_name"]
    os.environ["XZ_OPT"] = os.environ.get("XZ_OPT") or "-0 -T0"
    versions = hub_versions()
    min_ver = args.min_version or versions[-1][0]

    print(f"== Local test from version {min_ver}, nothing will be published")
    remove_tarballs(folders["dist_dir"], template)  # only keep the latest test
    built, failed = build_local(folders, versions, set(), min_ver, template)
    if not built and not failed:
        print(f"Nothing was built, is {min_ver} newer than the latest version?")
    passed = bool(built) and not failed
    print(f"== Local test {'PASSED' if passed else 'FAILED'}")
    return 0 if passed else 1


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, func, summary, details=""):
        command = commands.add_parser(
            name,
            help=summary,
            description=f"{summary}\n\n{details}".strip(),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        command.set_defaults(func=func)
        return command

    add("pre-reqs", cmd_pre_reqs, "Install the packages needed, using apt.")

    command = add(
        "extract-image",
        cmd_extract_image,
        "Pull any Docker Hub image and extract its files.",
        "Runs docker-image-extract.sh.\n\n"
        "examples:\n"
        "  extract-image hello-world\n"
        "  extract-image -p linux/arm64/v8 hello-world:latest\n"
        "  extract-image hello-world:sha256:90659bf80b44...",
    )
    command.add_argument(
        "-p", dest="platform", metavar="PLATFORM",
        help="platform to pull (default: linux/amd64)",
    )  # fmt: skip
    command.add_argument(
        "-o", dest="out_dir", metavar="OUT_DIR",
        help="directory to extract to (default: out_dir in config.toml)",
    )  # fmt: skip
    command.add_argument(
        "image", metavar="IMAGE[:REF]",
        help="REF is a tag or a sha256: digest (default: latest)",
    )  # fmt: skip

    command = add(
        "make-one",
        cmd_make_one,
        "Build the tarball of one version, without publishing it.",
        "The tarball is put in its work_dir from config.toml, and the extracted image\n"
        "is left there to look at, until the next build.  Doesn't need root.\n"
        "XZ_OPT defaults to -T0.",
    )
    command.add_argument("version", metavar="VERSION", help="full version, like 3.8.1")

    add(
        "make-all-github",
        cmd_make_all_github,
        "Build and release every version that isn't released yet, oldest first.",
        "The releases on github are the record of what is done, so a version that\n"
        "fails is tried again on the next run, and deleting a release and its tag\n"
        "gets it rebuilt.\n\n"
        f"Each release adds a line to {GITHUB_LOG.name}, which is committed\n"
        "and pushed to the current branch right away.  Tarballs are uploaded from its\n"
        "dist_dir from config.toml, and deleted from there afterwards.\n\n"
        "Needs GH_TOKEN and GITHUB_SHA, both provided by the github workflow.\n"
        "Versions older than min_ver in config.toml are ignored.",
    )

    add(
        "make-all-local",
        cmd_make_all_local,
        "Build every version that isn't in dist_dir yet, oldest first.",
        "Like make-all-github, but on this machine: nothing is published, and neither root\n"
        "nor github is needed.  The tarballs in its dist_dir from config.toml are the\n"
        "record of what is done, so a version that fails is tried again on the next\n"
        "run, and deleting a tarball gets it rebuilt.\n\n"
        f"Each build adds a line to {LOCAL_LOG.name}, which isn't committed.\n\n"
        "Versions older than min_ver in config.toml are ignored.\n"
        "XZ_OPT defaults to -T0.",
    )

    command = add(
        "test-local",
        cmd_test_local,
        "Run the release build on this machine, without publishing anything.",
        "Doesn't need root.  The tarballs are put in its dist_dir from config.toml,\n"
        "replacing those of the previous test.  Compression is fast by default, set\n"
        "XZ_OPT=-T0 for the same file size as the CI.",
    )
    command.add_argument(
        "min_version", metavar="MIN_VERSION", nargs="?",
        help="build every version from this one up (default: only the latest)",
    )  # fmt: skip

    return parser.parse_args()


def main():
    # Keep our output in order with that of the commands we run.
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()
    try:
        return args.func(args)
    except (BuildError, OSError, subprocess.CalledProcessError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
