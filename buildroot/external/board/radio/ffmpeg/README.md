# FFmpeg patch base

The pinned Buildroot recipe is retained, but `native-security.mk` redirects its
package patch base here. The selected patches and source/license hashes live in
`../patches/ffmpeg/6.1.7/`, applied through the global patch directory exactly once.

Retained from Buildroot: VAAPI empty-picture protection, MIPS build fixes and
extra-library linkage handling. The SSSE3, MMAL, PCM pointer-type and VAAPI
pointer-type patches are superseded by the 6.1.7 source. Do not reverse or
reapply them. Recheck this selection when updating FFmpeg.
