"""
ARAM 海克斯助手 - 一键打包脚本
运行: python build.py
输出: dist/ARAMHelper/
"""
import subprocess
import shutil
import os
import sys
import time
import glob


APP_NAME = "ARAMHelper"
ENTRY_POINT = "gui_launcher.py"
ICON_PATH = os.path.join("assets", "icon.ico")
DIST_DIR = os.path.join("dist", APP_NAME)
RUNTIME_HOOK_DIR = os.path.join("runtime_hooks", "fix_tk.py")


def get_tk_runtime():
    """返回当前 Python 安装中的 Tk 运行时文件。"""
    base = sys.base_prefix
    tcl_dir = os.path.join(base, "tcl", "tcl8.6")
    tk_dir = os.path.join(base, "tcl", "tk8.6")
    required = {
        "_tkinter.pyd": os.path.join(base, "DLLs", "_tkinter.pyd"),
        "tcl86t.dll": os.path.join(base, "DLLs", "tcl86t.dll"),
        "tk86t.dll": os.path.join(base, "DLLs", "tk86t.dll"),
        "tkinter": os.path.join(base, "Lib", "tkinter"),
        "tcl8.6": tcl_dir,
        "tk8.6": tk_dir,
    }
    missing = [name for name, path in required.items() if not os.path.exists(path)]
    if missing:
        print(f"❌ Tk 运行时文件缺失: {', '.join(missing)}")
        return None
    return {
        "tcl_dir": tcl_dir,
        "tk_dir": tk_dir,
        "tkinter": required["_tkinter.pyd"],
        "tkinter_package": required["tkinter"],
        "tcl_dll": required["tcl86t.dll"],
        "tk_dll": required["tk86t.dll"],
    }


def check_dependencies():
    """检查打包依赖"""
    try:
        import PyInstaller
        print(f"✅ PyInstaller {PyInstaller.__version__}")
    except ImportError:
        print("❌ PyInstaller 未安装。运行: pip install pyinstaller")
        return False

    if not os.path.exists(ENTRY_POINT):
        print(f"❌ 入口文件不存在: {ENTRY_POINT}")
        return False

    if not os.path.exists(ICON_PATH):
        print(f"⚠ 图标文件不存在: {ICON_PATH}，将使用默认图标")

    if not get_tk_runtime():
        return False

    return True


def build():
    """执行 PyInstaller 打包"""
    global DIST_DIR
    tk_runtime = get_tk_runtime()
    if not tk_runtime:
        return False
    print(f"\n{'='*50}")
    print(f"  打包 {APP_NAME}")
    print(f"  入口: {ENTRY_POINT}")
    print(f"  模式: --onedir (单目录)")
    print(f"{'='*50}\n")

    # 排除不需要的大型包 (Anaconda 环境中容易被拖进来)
    EXCLUDES = [
        "torch", "torchvision", "torchaudio",
        "scipy", "pandas", "matplotlib",
        "PyQt5", "PyQt6", "PySide2", "PySide6", "qtpy",
        "IPython", "jupyter", "notebook", "nbformat", "nbconvert",
        "pytest", "black", "yapf", "jedi", "parso",
        "dask", "distributed", "numba", "llvmlite",
        "h5py", "tables", "sqlalchemy", "botocore", "boto3",
        "pyarrow", "openpyxl", "lxml",
        "docutils", "sphinx", "pygments",
        "zmq", "tornado",
        "lib2to3", "blib2to3",
        "cloudpickle",
        "onnxruntime.transformers",      # 这个子包依赖 torch
    ]

    # 使用唯一的时间戳生成一个新的分发父目录, 彻底避开旧目录的文件锁定
    timestamp = int(time.time())
    unique_dist = os.path.join("dist", f"build_{timestamp}")
    DIST_DIR = os.path.join(unique_dist, APP_NAME)

    # 构建命令
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onedir",
        "--noconsole",
        "--uac-admin",           # 默认请求管理员权限
        "--name", APP_NAME,
        "--noconfirm",       # 不确认覆盖
        "--clean",           # 清理缓存
        "--distpath", unique_dist,
        
        # 收集 rapidocr 完整包 (含 ONNX 模型)
        "--collect-all", "rapidocr_onnxruntime",

        # numpy: 完整收集 (Anaconda 环境需要)
        "--collect-all", "numpy",

        # onnxruntime: 只收集数据文件和二进制, 不收集子模块 (避免拖入 torch)
        "--collect-data", "onnxruntime",
        "--collect-binaries", "onnxruntime",

        # 运行时 hook: 修复 numpy 冻结环境检测
        "--runtime-hook", os.path.join("runtime_hooks", "fix_numpy.py"),
        # 显式带入 Tk，避免开发机 Tcl_LIBRARY 指向不可用路径时被 PyInstaller 排除
        "--runtime-hook", RUNTIME_HOOK_DIR,

        # Tk 运行时（Tcl/Tk 脚本、DLL 和 _tkinter 扩展）
        "--add-data", f"{tk_runtime['tcl_dir']};tcl/tcl8.6",
        "--add-data", f"{tk_runtime['tk_dir']};tcl/tk8.6",
        "--add-data", f"{tk_runtime['tkinter_package']};tkinter",
        "--add-binary", f"{tk_runtime['tkinter']};.",
        "--add-binary", f"{tk_runtime['tcl_dll']};.",
        "--add-binary", f"{tk_runtime['tk_dll']};.",

        # 隐式导入
        "--hidden-import", "pystray._win32",
        "--hidden-import", "PIL._tkinter_finder",
        "--hidden-import", "thefuzz",
        "--hidden-import", "rapidfuzz",
        "--hidden-import", "onnxruntime",
        "--hidden-import", "scripts",
        "--hidden-import", "scripts.lcu_connector",
        "--hidden-import", "scripts.hero_scraper",
        "--hidden-import", "scripts.updater",
        "--hidden-import", "scripts.utils",
        "--hidden-import", "scripts.license_core",
        "--hidden-import", "nacl",
        "--hidden-import", "nacl.signing",

        ENTRY_POINT,
    ]

    # 添加排除项
    for pkg in EXCLUDES:
        cmd.insert(-1, "--exclude-module")
        cmd.insert(-1, pkg)

    # 添加图标
    if os.path.exists(ICON_PATH):
        cmd.insert(-1, "--icon")
        cmd.insert(-1, ICON_PATH)

    # (原预清理逻辑已经上移)

    print("执行命令:")
    print(" ".join(cmd))
    print()

    result = subprocess.run(cmd, cwd=os.path.dirname(os.path.abspath(__file__)) or ".")
    if result.returncode != 0:
        print(f"\n❌ PyInstaller 打包失败 (exit code: {result.returncode})")
        return False

    print("\n✅ PyInstaller 打包完成")
    return True


def copy_runtime_files():
    """复制运行时需要的数据文件到 dist 目录"""
    print("\n--- 复制运行时文件 ---")

    # 复制 data/ 目录 (CSV, JSON - 用户可更新)
    src_data = "data"
    dst_data = os.path.join(DIST_DIR, "data")
    if os.path.exists(src_data):
        if os.path.exists(dst_data):
            shutil.rmtree(dst_data)
        shutil.copytree(src_data, dst_data)
        print(f"✅ data/ → {dst_data}")
    else:
        print(f"⚠ data/ 不存在，跳过")

    # 复制 assets/ 目录 (图标)
    src_assets = "assets"
    dst_assets = os.path.join(DIST_DIR, "assets")
    if os.path.exists(src_assets):
        if os.path.exists(dst_assets):
            shutil.rmtree(dst_assets)
        shutil.copytree(src_assets, dst_assets)
        print(f"✅ assets/ → {dst_assets}")
    else:
        print(f"⚠ assets/ 不存在，跳过")

    print("✅ 运行时文件复制完成")


def cleanup_bloat():
    """移除不必要的大型 DLL (CUDA/TensorRT/MKL 等)"""
    import glob
    internal = os.path.join(DIST_DIR, "_internal")
    if not os.path.exists(internal):
        return

    print("\n--- 清理不必要的大型文件 ---")

    patterns = [
        # CUDA / TensorRT (不需要, 仅用 CPU 推理)
        "onnxruntime/capi/onnxruntime_providers_cuda*",
        "onnxruntime/capi/onnxruntime_providers_tensorrt*",
        "nvinfer*", "nvcuda*", "cudnn*", "cublas*",
        "cufft*", "curand*", "cusparse*", "cusolver*",
        # MKL MPI 相关 (不需要)
        "mkl_blacs_*.dll",
        "mkl_cdft_*.dll",
        "mkl_scalapack_*.dll",
        "mkl_pgi_thread*.dll",
        "mkl_tbb_thread*.dll",
        "mkl_msg.dll",
        # 不需要的 MKL 微架构变体 (保留 mkl_core, mkl_rt, mkl_def, mkl_intel_thread)
        "mkl_avx.2.dll",
        "mkl_avx2.2.dll",
        "mkl_avx512.2.dll",
        "mkl_mc.2.dll",
        "mkl_mc3.2.dll",
        "mkl_vml_avx.2.dll",
        "mkl_vml_avx2.2.dll",
        "mkl_vml_avx512.2.dll",
        "mkl_vml_mc.2.dll",
        "mkl_vml_mc3.2.dll",
        # OpenCV ffmpeg (不需要视频)
        "cv2/opencv_videoio_ffmpeg*",
        # onnxruntime training 相关
        "onnxruntime/training/**",
        # numpy 文档和 f2py
        "numpy/f2py/**",
        "numpy/doc/**",
        # selenium 不需要的浏览器驱动
        "selenium/webdriver/firefox/**",
        "selenium/webdriver/edge/**",
        "selenium/webdriver/safari/**",
    ]

    freed = 0
    for pat in patterns:
        for f in glob.glob(os.path.join(internal, pat)):
            sz = os.path.getsize(f)
            for attempt in range(5):
                try:
                    if os.path.isfile(f):
                        os.remove(f)
                    elif os.path.isdir(f):
                        shutil.rmtree(f, ignore_errors=True)
                    freed += sz
                    break
                except PermissionError:
                    time.sleep(1)
            else:
                print(f"⚠ 无法删除文件 (已被锁定): {f}")

    if freed > 0:
        print(f"✅ 已清理 {freed / 1024 / 1024:.0f} MB 不必要的文件 (CUDA/MKL/ffmpeg)")

    # 清理 numpy 内部的 setup.py (防止"source directory"误检测)
    numpy_dir = os.path.join(internal, "numpy")
    if os.path.exists(numpy_dir):
        count = 0
        for root, dirs, files in os.walk(numpy_dir):
            for f in files:
                if f in ('setup.py', 'setup.cfg'):
                    full_p = os.path.join(root, f)
                    for attempt in range(5):
                        try:
                            os.remove(full_p)
                            count += 1
                            break
                        except PermissionError:
                            time.sleep(1)
            # 也删除 tests 目录减小体积
            if 'tests' in dirs:
                full_test_dir = os.path.join(root, 'tests')
                for attempt in range(5):
                    try:
                        shutil.rmtree(full_test_dir, ignore_errors=True)
                        break
                    except Exception:
                        time.sleep(1)
                dirs.remove('tests')
        if count > 0:
            print(f"✅ 已清理 numpy 内部 {count} 个 setup 文件")


def print_summary():
    """打印打包结果摘要"""
    print(f"\n{'='*50}")
    print(f"  ✅ 打包完成!")
    print(f"{'='*50}")
    print(f"\n  输出目录: {os.path.abspath(DIST_DIR)}")
    print(f"  可执行文件: {os.path.join(DIST_DIR, APP_NAME + '.exe')}")

    # 计算目录大小
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(DIST_DIR):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            total_size += os.path.getsize(fp)
    size_mb = total_size / (1024 * 1024)
    print(f"  总大小: {size_mb:.1f} MB")

    print(f"\n  分发方式: 将 {DIST_DIR}/ 整个文件夹打成 ZIP 发给用户")
    print(f"  用户使用: 解压后双击 {APP_NAME}.exe 即可运行\n")


def main():
    # 修复 Windows 控制台编码
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace', line_buffering=True)
    os.system('chcp 65001 >nul 2>&1')

    os.chdir(os.path.dirname(os.path.abspath(__file__)) or ".")

    if not check_dependencies():
        return

    if not build():
        return

    copy_runtime_files()
    cleanup_bloat()
    print_summary()


if __name__ == "__main__":
    main()
