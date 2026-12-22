## Prerequisites

Run the commands below from the repository root. Install the KCI dependencies
in a Python virtual environment. Building a group also requires Docker Buildx.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
```

## Staging and production builds

Local builds pull their base images from Docker Hub. Before each staging or
production build, the `mirror-base-images` job copies new or changed base images
to KernelCI's packages under `ghcr.io/kernelci/mirror`. The builds select those
copies with the `BASE_IMAGE_REGISTRY` build argument. When adding
a base image or changing its tag, update the list in
[`docker_images.yml`](../../.github/workflows/docker_images.yml).

The workflow checks out Core, API and Pipeline once. It renders the Dockerfiles
and Bake definitions from [`images.yaml`](images.yaml) at the selected Core
revision. This lets staging test a new image alongside its templates without
changing the workflow. Production uses the three revisions passed by the
release workflow.

Each named group runs on one runner. Buildx Bake shares identical steps and
runs independent steps in parallel. For example, the arm64 perf and kselftest
images share the host tools, Core, TuxMake and the cross compiler. Keep related
images together and limit group sizes to fit the runner's disk. A failed build
prevents publication of its group. Other groups continue.

Add compiler targets under `compiler` and images needed even when
`SKIP_COMPILER_IMAGES` is set under `misc`. Groups with the same name in both
sections run together in a full build. This lets KUnit share the x86 compiler
with kselftest and still build on its own when compilers are skipped. A misc
image can set `group_without_compilers` to use a different group in that mode.
Pipeline uses a spare runner so its longer build can run alongside the other
services.

To inspect a group locally and build it without publishing, use a fresh output
directory and a local prefix.

```sh
plans=$(mktemp -d)
./kci docker generate-bake "$plans" --prefix=local/ --build-arg core_rev=main
(cd "$plans/gcc-16-arm" && docker buildx bake --print)
(cd "$plans/gcc-16-arm" && docker buildx bake --load)
```

The command prints a JSON list of group names. It accepts
`--skip-compiler-images` and the same `--build-arg` options as `kci docker build`.
Build arguments are stored in the generated files. Keep credentials out of
them. Single-image builds retain their original compiler cache order so a
change in `core_rev` can reuse the toolchain.

## Docker images and tag names

The image name identifies the main tool or service, such as `clang-23`,
`gcc-16`, `k8s` or `kernelci`. The tag can include a target CPU architecture
followed by optional fragments. Use a prefix to select a registry and namespace.

    {{ prefix }}{{ image }}:{{ arch }}{{ -fragment1 }}{{ -fragment2 }}{{ ... }}

Fragments add features to the image. For example,
`kernelci/gcc-16:x86-kunit-kernelci` includes the GCC 16 toolchain, KUnit
dependencies and Core tools. Its staging counterpart on GHCR is
`ghcr.io/kernelci/staging-gcc-16:x86-kunit-kernelci`.

## Command line syntax

Use `name` and `generate` to inspect an image without building it.

```sh
./kci docker name gcc-16 kunit kernelci --arch=x86 --prefix=kernelci/
./kci docker generate gcc-16 kunit kernelci --arch=x86
```

For individual builds, `kci docker build` renders a Dockerfile from the same
Jinja2 templates and builds and tags the image through the Python Docker SDK.
The following examples build a plain toolchain, a compiler with kselftest
and Core tools, and a Core image at a specified revision.

```sh
./kci docker build gcc-16 --arch=x86 --prefix=local/ --verbose
./kci docker build clang-23 kselftest kernelci --arch=arm64 --prefix=local/
./kci docker build kernelci --build-arg core_rev=main --prefix=local/
```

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
