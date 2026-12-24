# Third-party notices

NestingStudio Community source does not bundle Qt, Shapely, NumPy, GEOS, or ODA binaries. Installation obtains the declared Python dependencies separately. The dependency licences are separate from the NestingStudio source licence.

| Component | Role | Upstream licensing information |
| --- | --- | --- |
| Qt for Python (PySide6 and Shiboken) | Desktop UI and bindings | [Qt for Python](https://doc.qt.io/qtforpython-6/) documents open-source LGPLv3/GPLv3 and commercial terms; [notices for included components](https://doc.qt.io/qtforpython-6/licenses.html). Refer to the terms and notices shipped with the exact distribution used. |
| Shapely | Geometry operations | [Shapely licence](https://github.com/shapely/shapely/blob/main/LICENSE.txt), BSD 3-Clause. Attribution and licence terms are in the upstream distribution. |
| GEOS | Geometry engine used by Shapely | [GEOS project licence](https://libgeos.org/project/license/), LGPL 2.1. For packages that bundle GEOS, see the notices shipped with the Shapely package. |
| NumPy | Shapely dependency | [NumPy licence and bundled component notices](https://numpy.org/doc/stable/license.html). Refer to the notices shipped with the installed distribution. |
| pytest | Development/test dependency only | [pytest upstream licence](https://github.com/pytest-dev/pytest/blob/main/LICENSE), MIT. |
| ODA File Converter | Optional external program, only for DWG conversion | [ODA File Converter](https://www.opendesign.com/guestfiles/oda_file_converter), under ODA's own terms; it is not bundled. |

If a future release bundles dependency binaries, audit that exact package and include its applicable licence texts and notices before redistribution.

The community icon and the four OMAX test drawings in this candidate were created for this project. The drawings are synthetic fixtures, not customer drawings.
