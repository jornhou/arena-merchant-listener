# 免安装包是怎么拼出来的（v1.0.8 起）

v1.0.8 不再用 PyInstaller，release 包 = **源码 + 内置 CPython 运行时 + 样本**，双击 `.bat` 直接跑。
这样做的原因：PyInstaller 只能打包它自己平台的目标，CI / 无 Windows 环境里出不了 exe；而"运行时 + 源码"在任何机器上都能复现，体积也更小。

## 目录

```
战地行商听声辨物-1.0.8/
├─ listen.py                 仓库里的 listen.py，原样拷进来
├─ groups.json
├─ item-list.txt
├─ snd/  snd_boost/          17 组拾取音（默认不入库，从上一版 release 或本地采集拿）
├─ py/                       内置运行时
│  ├─ python.exe  pythonw.exe
│  ├─ python3.dll  python312.dll  vcruntime140.dll  vcruntime140_1.dll
│  ├─ DLLs/                  （去掉 test）
│  ├─ Lib/                   （去掉 test / idlelib / lib2to3 / ensurepip / site-packages 原内容）
│  │  ├─ tkinter/            tkinter 本体
│  │  └─ site-packages/      numpy 2.5.5、pyaudiowpatch 0.2.12.9（cp312-win_amd64 wheel 解出来的）
│  └─ tcl/                   （去掉 demos）
├─ 启动.bat                  pythonw listen.py，无控制台
├─ 启动-带窗口.bat           python listen.py，看日志
├─ 选输出设备.bat            python listen.py --select-device
├─ 诊断.bat                  python listen.py --diag > 诊断.txt
└─ 说明.txt
```

## 复现步骤

1. 找一个 Windows x64 上装好的 CPython 3.12（官方安装版即可，`python-build-standalone` 的 `install_only_stripped` 更小，但两者结构一致）。
2. 把 `python.exe / pythonw.exe / python3.dll / python312.dll / vcruntime140*.dll` 拷到 `py/`。
3. `robocopy <py>\DLLs py\DLLs /E /XD test`
4. `robocopy <py>\Lib py\Lib /E /XD test idlelib lib2to3 ensurepip site-packages tkinter`，再单独
   `robocopy <py>\Lib\tkinter py\Lib\tkinter /E /XD test`
5. `robocopy <py>\tcl py\tcl /E /XD demos`
6. 装依赖到内置 site-packages：
   ```
   pip download --only-binary=:all: --platform win_amd64 --python-version 3.12 --implementation cp --no-deps -d wheels numpy==2.5.5 pyaudiowpatch==0.2.12.9
   pip install --no-deps --target py\Lib\site-packages wheels\numpy-*.whl wheels\pyaudiowpatch-*.whl
   ```
7. 删掉 `py\Lib\site-packages\numpy` 下的 `tests` 和 `f2py`（纯减体积，不影响运行）。
8. 所有 `.bat` 存成 **CRLF + UTF-8**，首行 `chcp 65001 >nul`，并且用 `cd /d "%~dp0"`，否则中文路径下会找不到文件。
9. 打包（Python 一段就行）：
   ```python
   import os, zipfile
   root = "战地行商听声辨物-1.0.8"
   with zipfile.ZipFile("战地行商听声辨物-v1.0.8-win64.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
       for dp, dn, fn in os.walk(root):
           for f in fn:
               p = os.path.join(dp, f)
               z.write(p, "战地行商听声辨物-1.0.8/" + os.path.relpath(p, root).replace("\\", "/"))
   ```

## 验收

解压到一个全新目录，跑：

```
py\python.exe listen.py --list
```

能看到回环设备列表即说明运行时（numpy / pyaudiowpatch / tkinter）都在。再双击 `启动.bat` 看小窗是否出现。
v1.0.8 包：2545 个文件，27.9 MB，解压后约 82 MB。
