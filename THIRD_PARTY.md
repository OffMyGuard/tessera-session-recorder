# Third-party components

This package bundles no third-party source code. The zip contains only files
written for this package. It runs on, or is tested with, the components below;
their existing licence notices are quoted or referenced as their authors
publish them.

## Used at run time (not bundled)

### Blender and its Python API (`bpy`)

The add-on runs inside Blender and calls its Python API (`bpy`, `bpy.props`).
No Blender source is copied into this package. Blender's own `copyright.txt`
(as shipped with Blender 5.0) states:

> This version of Blender has been originally released at www.blender.org.
> It is subject to the GNU GPL license, which is part of this download.
>
> Blender, the free and open source 3D creation suite
> Copyright (C) 2023  Blender Foundation
>
> This program is free software; you can redistribute it and/or modify
> it under the terms of the GNU General Public License as published by
> the Free Software Foundation; either version 2 of the License, or
> (at your option) any later version.

Blender's extension tooling files carry `SPDX-License-Identifier: GPL-2.0-or-later`.

### Python standard library

The core package and the add-on use only the Python standard library (Python
3.10 or newer; `tomllib` is used when present, Python 3.11+). Python is
distributed by the Python Software Foundation under the Python Software
Foundation License Version 2. No Python source is copied into this package.

## Used only for development (not bundled)

| Component | Use | Licence as declared by its authors |
|-----------|-----|------------------------------------|
| pytest | running `tests/` | MIT (package metadata `License-Expression: MIT`) |
| Blender (any version 4.0 or newer) | running `tests/blender_e2e.py` | as quoted above |

## Not used

No networking, telemetry, audio, image or machine-learning library is used or
bundled.
