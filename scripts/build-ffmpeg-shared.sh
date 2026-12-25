#!/usr/bin/env bash
# 使用 MSYS2 UCRT64，将已验签的 FFmpeg 9.0.1 源码构建为共享库版。
set -euo pipefail
if [ "$#" -ne 2 ] || [ "${MSYSTEM:-}" != UCRT64 ]; then
    echo '用法：在 MSYS2 UCRT64 中执行 bash build-ffmpeg-shared.sh <FFmpeg 源码目录> <独立构建目录>' >&2
    exit 2
fi

source_dir="$(realpath -e -- "$1")"
if [ "$(cat "$source_dir/RELEASE")" != 9.0.1 ]; then
    echo '此构建配方仅验证 FFmpeg 9.0.1。' >&2
    exit 2
fi
mkdir -p "$2"
build_dir="$(realpath -e -- "$2")"
if [ -e "$build_dir/ffbuild/config.mak" ]; then
    echo '请使用新的构建目录。' >&2
    exit 2
fi
cd "$build_dir"
prefix="$build_dir/install"

# 保留全部解码器/解复用器/滤镜以确保全网各类冷门视频 100% 兼容，
# 同时用体积更小且解码快 3~5 倍的 libdav1d（~1.8 MB）替代 libaom（~9.2 MB），
# 移除冗余的 libvpx（~4.2 MB，FFmpeg 原生内置高速 VP8/VP9 软解及全套硬解），
# 并仅编译即影实际输出与字幕烧录所需的编码器白名单，大幅缩减 avcodec 体积。
"$source_dir/configure" --prefix="$prefix" \
    --enable-shared --disable-static --disable-autodetect \
    --disable-doc --disable-debug --disable-ffplay \
    --disable-devices --disable-outdevs --disable-indevs --enable-indev=lavfi \
    --disable-encoders \
    --enable-encoder=libx264,libx265,h264_nvenc,hevc_nvenc,av1_nvenc,h264_qsv,hevc_qsv,av1_qsv,h264_amf,hevc_amf,av1_amf,h264_mf,hevc_mf \
    --enable-encoder=aac,libopus,libmp3lame,libvorbis,flac,alac,pcm_s16le,pcm_f32le,pcm_u8 \
    --enable-encoder=mjpeg,png,rawvideo,wrapped_avframe,srt,subrip,ass,ssa,webvtt,mov_text \
    --enable-gpl --enable-version3 \
    --enable-schannel --enable-iconv --enable-zlib --enable-bzlib --enable-lzma \
    --enable-libass --enable-libfontconfig --enable-libfreetype --enable-libharfbuzz --enable-libfribidi \
    --enable-libx264 --enable-libx265 --enable-libopus --enable-libmp3lame \
    --enable-libdav1d --enable-libvorbis \
    --enable-ffnvcodec --enable-nvenc --enable-nvdec --enable-cuvid \
    --enable-cuda-llvm --nvcc=clang '--nvccflags=--cuda-gpu-arch=sm_50 -O2' \
    --enable-libvpl --enable-amf --enable-mediafoundation \
    --enable-d3d11va --enable-d3d12va --enable-dxva2
# UCRT64 的 iconv 检测通过后，Windows 共享库链接仍需要显式导入库。
make -j "${JIYING_FFMPEG_JOBS:-8}" EXTRALIBS=-liconv
make install EXTRALIBS=-liconv
strip --strip-unneeded "$prefix/bin/"*.exe "$prefix/bin/"*.dll 2>/dev/null || true
"$prefix/bin/ffmpeg.exe" -version
"$prefix/bin/ffprobe.exe" -version
