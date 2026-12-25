# SPDX-License-Identifier: LGPL-2.1-or-later
"""Render the configured KCI images into self-contained Buildx Bake groups."""

import json
import re
from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field

from kernelci.docker import Docker

Arch = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
GroupName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]


class BakeImage(BaseModel):
    """A KCI image and its fragments for one or more architectures."""

    model_config = ConfigDict(extra="forbid")

    image: str = Field(pattern=r"^\S+( \S+)*$")
    arches: Optional[list[Arch]] = Field(default=None, min_length=1)
    group_without_compilers: Optional[GroupName] = None

    def expand(self, prefix):
        """Use the same names and templates as individual KCI builds."""
        image, *fragments = self.image.split()
        for arch in self.arches or [None]:
            yield Docker(image, fragments, arch, prefix, None)


class BakeConfig(BaseModel):
    """Groups of compiler and miscellaneous images from images.yaml."""

    model_config = ConfigDict(extra="forbid")

    compiler: dict[GroupName, list[BakeImage]]
    misc: dict[GroupName, list[BakeImage]]

    def groups(self, prefix, skip_compiler_images):
        """Merge matching groups and apply compiler-free overrides."""
        groups = {}
        sections = (
            [self.misc] if skip_compiler_images else [self.compiler, self.misc]
        )
        for section in sections:
            for group, images in section.items():
                if not images:
                    raise ValueError(f"Empty Docker build group {group}")
                for image in images:
                    name = group
                    if skip_compiler_images and image.group_without_compilers:
                        name = image.group_without_compilers
                    groups.setdefault(name, []).extend(image.expand(prefix))
        if not groups:
            raise ValueError("No Docker images selected")
        return groups

    def write(self, output, prefix, buildargs, skip_compiler_images=False):
        """Write one directory per runner and return the matrix group names."""
        groups = self.groups(prefix, skip_compiler_images)
        seen = set()
        for group, images in groups.items():
            _write_group(output / group, images, buildargs, seen)
        return list(groups)


def _write_group(directory, images, buildargs, seen):
    """Use one Bake target per image, with unique tags across runners."""
    directory.mkdir(parents=True)
    targets = {}
    for helper in images:
        _, _, name = helper.get_image_name()
        if name in seen:
            raise ValueError(f"Duplicate Docker image {name}")
        seen.add(name)
        target = re.sub(r"[^a-zA-Z0-9_-]", "-", name.rsplit("/", 1)[-1])
        if target in targets:
            raise ValueError(f"Duplicate Bake target {target}")
        # Separate files keep Dockerfile variables out of Bake's
        # own interpolation syntax.
        dockerfile = directory / f"{target}.Dockerfile"
        dockerfile.write_text(
            helper.get_dockerfile(grouped=True) + "\n", encoding="utf-8"
        )
        targets[target] = {
            "dockerfile": dockerfile.name,
            "tags": [name],
            "args": buildargs,
        }
    bake = {
        "group": {"default": {"targets": list(targets)}},
        "target": targets,
    }
    (directory / "docker-bake.json").write_text(
        json.dumps(bake, indent=2) + "\n", encoding="utf-8"
    )
