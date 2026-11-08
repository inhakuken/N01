# 便携版里打包的第三方组件

这个便携包重新分发了下面这些组件，各自的许可证归原作者所有。
本仓库自己的代码是 MIT（见 `LICENSE`）。

| 组件 | 版本 | 许可证 | 来源 |
| --- | --- | --- | --- |
| Python | 3.12.10 (embeddable) | PSF License | https://www.python.org/downloads/windows/ |
| Pillow | 13.0.0 | HPND | https://python-pillow.org/ |
| numpy | 2.5.4 | BSD-3-Clause | https://numpy.org/ |
| websockets | 17.4 | BSD-3-Clause | https://github.com/python-websockets/websockets |
| ffmpeg | 9.0.2 (gyan essentials build) | GPL v3 | https://www.gyan.dev/ffmpeg/builds/ |
| silk-python (pysilk) | 0.2.9 | BSD | https://github.com/synodriver/pysilk |
| cffi | 2.1.1 | MIT | https://cffi.readthedocs.io/ |
| pycparser | 3.12 | BSD-3-Clause | https://github.com/eliben/pycparser |

ffmpeg 的 exe 取自 `imageio-ffmpeg` 的 wheel（里面就是 gyan essentials 构建）。
它是 GPL 构建：再分发这个便携包时，保留本文件，并按 GPL 的要求提供对应源码的
获取方式（上面的 gyan.dev 链接即可）。
