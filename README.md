# southof-joplin-server-via-docker

Look, you can't think that docker being your ownly mechanism for deploying
things is a GOOD IDEA.  It's NOT!   It's a terrible idea.

I like Joplin, but think it should produce real build artifacts for deployment
outside of docker.  Call me crazy, but I should not need docker to host the
Joplin Server.

This project will output a tar ball for whatever is hosted on docker hub for
joplin server.  Thus freeing us from the need to run docker for this purpose.

Plan is to eventually add some docs for how to host on a debian/ubuntu
system.

## how it works

Make a tarball from the extracted files from the official joplin-server docker
images.  Executed by GitHub Actions on a daily schedule.

For each version, `southof-joplin-server.py make-all-github` does this:

1. **Download:** `docker-image-extract.sh` pulls the `joplin/server` image from
   Docker Hub and unpacks its files into `joplin-extract/`.  No container is
   started.
2. **Select:** only `packages` and, if present, the top-level `node_modules` are
   moved from the image's `/home/joplin` into a staging folder called `joplin/`.
   The rest of the image, such as the operating system files and Node itself, is
   left out.
3. **Check:** `check-artifact.js` runs in a chroot of the extracted image, using
   the image's own Node, to confirm that the server's `@joplin` modules load.
4. **Pack:** the tarball is created with this command, where `-J` means xz
   compression, and `XZ_OPT=-T0` makes it use all CPU cores:

   ```
   tar -C joplin-extract/stage -cJf southof-joplin-server-<version>.tar.xz joplin
   ```
5. **Upload:** `gh release create` attaches the tarball to a GitHub release tagged
   `v<version>`.

So the tarball is a repackaged subset of the official image.  Nothing is compiled
from Joplin's source.
