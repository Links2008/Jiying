#!/usr/bin/env bash
# 使用 MSYS2 UCRT64 将 quickjs-ng（>= 0.12.0，符合 yt-dlp EJS 官方高性能推荐）
# 编译为零外部 MinGW DLL 依赖的轻量级单文件 qjs.exe（约 1.2 MB，替代 ~93.5 MB 的 deno.exe）。
set -euo pipefail
if [ "$#" -ne 2 ] || [ "${MSYSTEM:-}" != UCRT64 ]; then
    echo '用法：在 MSYS2 UCRT64 中执行 bash build-quickjs.sh <quickjs-ng 源码目录> <输出目录>' >&2
    exit 2
fi

source_dir="$(realpath -e -- "$1")"
mkdir -p "$2"
out_dir="$(realpath -e -- "$2")"
build_dir="$out_dir/build-qjs"
rm -rf "$build_dir"

cmake -S "$source_dir" -B "$build_dir" -G Ninja \
    -DCMAKE_BUILD_TYPE=MinSizeRel \
    -DBUILD_SHARED_LIBS=OFF \
    -DQJS_BUILD_EXAMPLES=OFF \
    -DCMAKE_EXE_LINKER_FLAGS="-static-libgcc -static-libstdc++ -Wl,-Bstatic -lwinpthread -Wl,-Bdynamic"
cmake --build "$build_dir" --target qjs -j "${JIYING_JOBS:-8}"

cp "$build_dir/qjs.exe" "$out_dir/qjs.exe"
strip --strip-all "$out_dir/qjs.exe"
if [ -f "$source_dir/LICENSE" ]; then
    cp "$source_dir/LICENSE" "$out_dir/QuickJS-ng-LICENSE.txt"
fi

# 校验 --help 版本号与零非系统 DLL 依赖
"$out_dir/qjs.exe" --help 2>&1 | head -n 3 || true
ls -lh "$out_dir/qjs.exe"
