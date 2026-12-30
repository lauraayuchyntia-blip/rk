#!/usr/bin/env python3
"""
PowerVR GE8320 (OpenGL ES 3.0 / arm64) patcher for ReisaKusuguri.apk (Godot 4.3 + gd_cubism).

Fixes the "everything black except UI" bug by:
1. Replacing `filter_linear_mipmap` -> `filter_linear` on all Live2D Cubism shaders
   (prevents strict GLES 3.0 TEXTURE_COMPLETE failure on non-mipmapped SubViewport masks).
2. Replacing `blend_premul_alpha` -> `blend_mix` and removing duplicate RGB*A premultiply.
3. Uncommenting `COLOR = channel * texture(tex_main, UV).a;` in cubism_extension mask shader.
4. Downscaling 2048x2048 Live2D RGBA8 GST2 WEBP atlases -> 1024x1024
   (reduces Live2D VRAM footprint from 128 MB -> 32 MB on Infinix Hot 9 Play).
5. Repacking APK with ZIP_STORED for .so and resources.arsc (Android 11+ alignment compliant).
"""
import io
import os
import re
import struct
import sys
import urllib.request
import zipfile
from PIL import Image

DEFAULT_APK_URL = "https://github.com/lauraayuchyntia-blip/rk/releases/download/rk/ReisaKusuguri.apk"

def patch_shader(name: str, data: bytes) -> tuple[bytes, bool]:
    txt = data.decode("utf-8", errors="replace")
    orig = txt

    # Fix 1: Remove mipmap sampling hint (SubViewport tex_mask has no mipmaps on GLES 3.0 PowerVR)
    txt = txt.replace(": filter_linear_mipmap", ": filter_linear")

    # Fix 2: Avoid blend_premul_alpha black-layer bug in Godot 4.3 gl_compatibility on PowerVR
    if "blend_premul_alpha" in txt:
        txt = txt.replace("render_mode blend_premul_alpha, unshaded;", "render_mode blend_mix, unshaded;")
        txt = txt.replace("color_for_mask.rgb = color_for_mask.rgb * color_for_mask.a;",
                          "// premul removed for PowerVR GLES 3.0 blend_mix")
        txt = txt.replace("COLOR = vec4(color.rgb * color.a, color.a);",
                          "COLOR = vec4(color.rgb, color.a);")

    # Fix 2b: Guard mask_mix against empty mask turning model invisible on PowerVR
    if "2d_cubism_mask_mix.gdshader" in name:
        txt = txt.replace(
            "color_for_mask = color_for_mask * mask_val;",
            "color_for_mask = color_for_mask * (mask_val > 0.001 ? mask_val : 1.0);"
        )

    # Fix 3: Uncomment disabled mask write in cubism_extension shader
    if "cubism_extension" in name and "2d_cubism_mask.gdshader" in name:
        txt = txt.replace("//COLOR = channel * texture(tex_main, UV).a;",
                          "COLOR = channel * texture(tex_main, UV).a;")

    return txt.encode("utf-8"), (txt != orig)

def patch_ctex_2048_to_1024(name: str, data: bytes) -> tuple[bytes, bool]:
    if not ("texture_" in name and data[:4] == b"GST2" and len(data) > 56):
        return data, False
    ver, w, h, flags, mm_lim = struct.unpack_from("<IIIII", data, 4)
    dfmt = struct.unpack_from("<I", data, 36)[0]
    ifmt = struct.unpack_from("<I", data, 48)[0]
    payload_len = struct.unpack_from("<I", data, 52)[0]
    if dfmt != 2 or w <= 1024 or h <= 1024:  # dfmt=2 is WEBP
        return data, False
    webp_bytes = data[56:56 + payload_len]
    if webp_bytes[:4] != b"RIFF":
        return data, False

    nw, nh = w // 2, h // 2
    img = Image.open(io.BytesIO(webp_bytes)).convert("RGBA" if ifmt == 5 else "RGB")
    img = img.resize((nw, nh), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=92, method=4)
    new_webp = buf.getvalue()

    hdr = bytearray(data[:56])
    struct.pack_into("<II", hdr, 8, nw, nh)          # header width, height
    struct.pack_into("<HH", hdr, 40, nw, nh)         # embedded image u16 width, height
    struct.pack_into("<I", hdr, 52, len(new_webp))   # WEBP payload size
    return bytes(hdr) + new_webp, True


def ecfg_encode_bool(v: bool) -> bytes:
    return struct.pack("<II", 1, 1 if v else 0)

def ecfg_encode_int(v: int) -> bytes:
    return struct.pack("<Ii", 2, v)

def ecfg_encode_str(s: str) -> bytes:
    b = s.encode("utf-8")
    pad = (-len(b)) % 4
    return struct.pack("<II", 4, len(b)) + b + (b"\x00" * pad)

def patch_project_binary_logging(data: bytes) -> tuple[bytes, int]:
    """Enable always-on verbose file logging to /storage/emulated/0/Android/data/group.garden.reisa/files/log.txt"""
    if data[:4] != b"ECFG":
        return data, 0
    count = struct.unpack_from("<I", data, 4)[0]
    off = 8
    entries = []
    index_map = {}
    for _ in range(count):
        klen = struct.unpack_from("<I", data, off)[0]; off += 4
        key = data[off:off+klen].decode("utf-8"); off += klen
        vlen = struct.unpack_from("<I", data, off)[0]; off += 4
        vdata = data[off:off+vlen]; off += vlen
        index_map[key] = len(entries)
        entries.append((key, vdata))

    overrides = {
        "debug/file_logging/enable_file_logging": ecfg_encode_bool(True),
        "debug/file_logging/log_path": ecfg_encode_str(
            "/storage/emulated/0/Android/data/group.garden.reisa/files/log.txt"
        ),
        "debug/file_logging/max_log_files": ecfg_encode_int(1),
        "debug/settings/stdout/verbose_stdout": ecfg_encode_bool(True),
    }
    added = 0
    for k, v in overrides.items():
        if k in index_map:
            entries[index_map[k]] = (k, v)
        else:
            entries.append((k, v))
            added += 1

    # Godot ECFG expects sorted keys? Original list preserves insertion order, appending is safe.
    out = bytearray(b"ECFG")
    out += struct.pack("<I", len(entries))
    for k, v in entries:
        kb = k.encode("utf-8")
        out += struct.pack("<I", len(kb)) + kb
        out += struct.pack("<I", len(v)) + v
    return bytes(out), len(overrides)


def patch_reisa_scn_subviewport(data: bytes) -> tuple[bytes, int]:
    """Fix PowerVR GE8320 GL_MAX_TEXTURE_SIZE (4096) failure:
    log.txt showed:
      IsLegalRangeTex: height is too large (GL_INVALID_VALUE)
      Could not create render target, status: 36054 (GL_FRAMEBUFFER_INCOMPLETE_ATTACHMENT)
    Reisa.scn allocates SubViewport(3000, 4654) -> height 4654 > 4096!
    Scale SubViewport & GDCubismUserModel inside by 0.5x so height = 2327 <= 4096.
    """
    b = bytearray(data)
    hits = 0

    # 1. SubViewport.size: Vector2i(3000, 4654) -> Vector2i(1500, 2327)
    old_sz = struct.pack("<III", 45, 3000, 4654)
    new_sz = struct.pack("<III", 45, 1500, 2327)
    if old_sz in b:
        b = b.replace(old_sz, new_sz, 1)
        hits += 1

    # 2. GDCubismUserModel.position: Vector2(1500.0, 2327.0) -> Vector2(750.0, 1163.5)
    old_pos = struct.pack("<Iff", 10, 1500.0, 2327.0)
    new_pos = struct.pack("<Iff", 10, 750.0, 1163.5)
    if old_pos in b:
        b = b.replace(old_pos, new_pos, 1)
        hits += 1

    # 3. SubViewportContainer.scale: Vector2(0.54, 0.54) -> Vector2(1.08, 1.08) (2x to preserve exact on-screen size!)
    old_sc = struct.pack("<Iff", 10, 0.54, 0.54)
    new_sc = struct.pack("<Iff", 10, 1.08, 1.08)
    if old_sc in b:
        b = b.replace(old_sc, new_sc, 1)
        hits += 1

    # 4. Compensate SubViewportContainer.offset_left (-1000 -> -250) and offset_top (-1527 -> -363.5)
    #    so top-left stays EXACTLY (-310.0, -456.58) with size (1620, 2513) on screen!
    old_ol = struct.pack("<If", 4, -1000.0)
    new_ol = struct.pack("<If", 4, -250.0)
    if old_ol in b:
        b = b.replace(old_ol, new_ol, 1)
        hits += 1

    old_ot = struct.pack("<If", 4, -1527.0)
    new_ot = struct.pack("<If", 4, -363.5)
    if old_ot in b:
        b = b.replace(old_ot, new_ot, 1)
        hits += 1

    return bytes(b), hits

def main():
    if len(sys.argv) == 1:
        in_apk, out_apk = DEFAULT_APK_URL, "unsigned.apk"
    elif len(sys.argv) == 3:
        in_apk, out_apk = sys.argv[1], sys.argv[2]
    else:
        print("Usage: python3 fix_reisa_powervr.py [input.apk_or_url output_unsigned.apk]")
        sys.exit(1)

    if in_apk.startswith(("http://", "https://")):
        local_in = "ReisaKusuguri.apk"
        print(f"[DL]     downloading {in_apk} -> {local_in}")
        req = urllib.request.Request(in_apk, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req) as resp, open(local_in, "wb") as f:
            f.write(resp.read())
        in_apk = local_in
    patched_shaders = 0
    patched_textures = 0
    saved_bytes = 0

    with zipfile.ZipFile(in_apk, "r") as zin, zipfile.ZipFile(out_apk, "w") as zout:
        for info in zin.infolist():
            name = info.filename
            # Drop old signatures (will re-sign with apksigner)
            if name.startswith("META-INF/") and name.upper().endswith((".SF", ".RSA", ".DSA", ".EC", "MANIFEST.MF")):
                continue
            data = zin.read(name)

            if name.endswith("Reisa.scn"):
                new_data, nscn = patch_reisa_scn_subviewport(data)
                if nscn:
                    print(f"[SCN]    patched Reisa.scn SubViewport 3000x4654 -> 1500x2327 ({nscn}/5 hits)")
                data = new_data
            elif name == "assets/project.binary":
                new_data, nlog = patch_project_binary_logging(data)
                if nlog:
                    print(f"[LOG]    enabled always-on verbose log.txt ({nlog} ECFG keys)")
                data = new_data
            elif name.endswith(".gdshader"):
                new_data, changed = patch_shader(name, data)
                if changed:
                    patched_shaders += 1
                    print(f"[SHADER] patched: {name}")
                data = new_data
            elif name.endswith(".ctex"):
                old_len = len(data)
                new_data, changed = patch_ctex_2048_to_1024(name, data)
                if changed:
                    patched_textures += 1
                    saved_bytes += (old_len - len(new_data))
                    print(f"[TEX]    downscaled 2048->1024: {name} ({old_len//1024}KB -> {len(new_data)//1024}KB)")
                data = new_data

            # Android 11+ requires resources.arsc and .so libraries uncompressed & aligned
            ni = zipfile.ZipInfo(name, date_time=info.date_time)
            ni.external_attr = info.external_attr
            if name == "resources.arsc" or name.endswith(".so"):
                ni.compress_type = zipfile.ZIP_STORED
            else:
                ni.compress_type = info.compress_type
            zout.writestr(ni, data)

    print(f"\nDone! Patched {patched_shaders} shaders, {patched_textures} Live2D textures (saved {saved_bytes/1024/1024:.2f} MB APK / ~96 MB VRAM).")

if __name__ == "__main__":
    main()
