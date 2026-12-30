# Software inside the KinDesk app

KinDesk is licensed under AGPL-3.0 (see `LICENSE`). Its source is at
https://github.com/chaitanyaprem/kindesk, under the tag of the version you installed.

The packaged app also contains the software below, unmodified except that files KinDesk doesn't use are
left out. `app-requirements.txt` in the KinDesk source lists every Python library with its exact version.

- **Python** (PSF license): text in `python/lib/python3.12/LICENSE.txt`.
  Built by https://github.com/astral-sh/python-build-standalone/tree/20261215, which also has the sources
  and licenses of the libraries built into it.
- **Python libraries**: each keeps its own license text in
  `python/lib/python3.12/site-packages/<name>-<version>.dist-info`.

These parts are under the GNU licenses. Their complete source code is available here:

| Software | License | Source code |
| --- | --- | --- |
| PyMuPDF 2.3 | AGPL-3.0 | https://pypi.org/project/pymupdf/2.3/#files |
| MuPDF 1.28.7 (inside PyMuPDF) | AGPL-3.0 | https://mupdf.com/downloads/archive/mupdf-1.28.7-source.tar.gz |
| libheif 1.23.7 (inside pillow-heif) | LGPL-3.0 | https://github.com/strukturag/libheif/tree/v1.23.7 |
| libde265 1.1.3 (inside pillow-heif) | LGPL-3.0 | https://github.com/strukturag/libde265/tree/v1.1.3 |
| x265 4.3 (inside pillow-heif) | GPL-2.0 or later | https://github.com/Multicorewareinc/x265/tree/4.3 |

pillow-heif 1.9.0 itself, with the scripts that build these libraries, is at
https://pypi.org/project/pillow-heif/1.9.0/#files. certifi (MPL-2.0) is at
https://pypi.org/project/certifi/2026.11.20/#files.

The texts of GPL-2.0, GPL-3.0 and LGPL-3.0 are next to this file.
