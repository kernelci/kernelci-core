## Prerequisites

The `kci docker` tool only requires Python 3 and the `docker` and `jinja2`
packages.  To install all this on a Debian-based distribution:

```
sudo apt update
sudo apt install -y python3 python3-pip
pip3 install -r requirements.txt
```

## Docker images and tag names

Local builds pull their base images from Docker Hub. Before each staging or
production build, the `mirror-base-images` job copies new or changed base images
to KernelCI's packages under `ghcr.io/kernelci/mirror`. Both build matrices
select those copies with the `BASE_IMAGE_REGISTRY` build argument. When adding
a base image or changing its tag, update the list in
[`docker_images.yml`](../../.github/workflows/docker_images.yml).

The base name for each Docker image follows the main application contained in
the image.  For example: `clang-14`, `gcc-10`, `k8s`, `kernelci`.  Then the tag
is composed of an optional kernel CPU architecture name when applicable
(currently only with GCC images) followed by optional additional fragments.  A
prefix must be provided to specify the Docker Hub account where the image should be
pushed, or for local name spaces.  The overall pattern looks like this:

    {{ prefix }}{{ image }}:{{ arch }}{{ -fragment1 }}{{ -fragment2 }}{{ ... }}

The fragment names are additional features to be added to the image.  These are
typically useful when running jobs in a local shell all in the same container.
For Kubernetes deployment in production, each step should be run in a separate
container which would only include one application.

Here are a few image names examples:

* `kernelci/gcc-10:x86`
* `kernelci/gcc-10:x86-kunit`
* `my-image/gcc-10:x86-kunit-kernelci`
* `kernelci/gcc-10:arm64-kselftest`
* `kernelci/clang-14`
* `kernelci/clang-14:kselftest`
* `kernelci`
* `kernelci/k8s`
* `pipeline-dev/k8s-kernelci`

## Command line syntax

See `kci docker --help` for the full details about how to use the tool.  It
generates a `Dockerfile` on the fly based on Jinja2 templates then builds it
and tags it with the Python SDK directly.  It's possible to dump it in a
`Dockerfile` and do a manual build.  Here are a few examples to get started:

Get the full name of a Docker image without building it:

    $ ./kci docker name gcc-10 kernelci --arch=x86 --prefix=kernelci/
    kernelci/gcc-10:x86-kernelci

Build an image with GCC only and a local prefix:

    $ ./kci docker build gcc-10 --arch=x86 --prefix=my-stuff/ --verbose
    Building my-stuff/gcc-10:x86
    $ docker images | grep my-stuff
    my-stuff/gcc-10                  x86                  8deb3fdc7ad9   17 seconds ago   584MB

Build an image with just the KernelCI core tools:

    $ ./kci docker build kernelci --prefix=my-stuff/
    Building my-stuff/kernelci

The plain images with just the compiler toolchains can be used to build Linux
kernels and related things such as KUnit and kselftest etc.  However they don't
contain the KernelCI core tools such as `kci_build`.  With the new pipeline,
when running tests in a local shell, typically the job will directly send the
result to the API from the same container.  That's where having mixed images
with both the compiler and KernelCI core tools.

For example, to build an image with Clang 14 and extra kselftest tools
installed, as well as the KernelCI core tools:

    $ ./kci docker build clang-14 kselftest kernelci --prefix=my-stuff/
    Building my-stuff/clang-14:kselftest-kernelci

Build the `kernelci` image with a particular revision using `--build-arg`:

    ./kci docker build kernelci --build-arg core_rev=staging-20220728.1 --prefix=kernelci/

## Perf build dependencies

The `perf` fragment installs target development packages, including Debian's
OpenCSD package and libdw for DWARF unwinding:

```sh
./kci docker build gcc-14 perf kernelci --arch=arm64 --prefix=my-stuff/
```

From the kernel source directory inside the image, build perf with CoreSight:

```sh
tuxmake --runtime=null --target-arch=arm64 --toolchain=gcc-14 CORESIGHT=1 perf
```

The direct TuxMake command above builds perf but does not bundle the OpenCSD
runtime libraries. KernelCI perf jobs stage the matching libraries and Debian
copyright notice before TuxMake packages `perf.tar.xz`. The bundle records the
installed package versions in `usr/share/doc/opencsd/build-info`. Other runtime
dependencies must be available on the target.
