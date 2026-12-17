---
title: "PNG Chunks and CRC Integrity"
slug: "png-chunks-and-crc"
tags: ["png", "chunks", "crc", "steganography", "forensics"]
---

# PNG Chunks and CRC Integrity

## What It Is

A PNG file is not a flat stream of pixels—it is an ordered sequence of self-contained blocks called **chunks**, starting right after the 8-byte PNG signature (`89 50 4E 47 0D 0A 1A 0A`). Critical chunks such as `IHDR` (image dimensions and color type), `IDAT` (compressed pixel data), and `IEND` (end of image) are required for decoding. Alongside them, the specification allows **ancillary chunks** like `tEXt`, `zTXt`, `iTXt`, or even custom private chunk types. Because viewers silently ignore ancillary chunks they do not recognize, CTF challenges frequently hide flags inside extra chunks or crop an image by editing `IHDR` height while leaving the original pixel rows intact inside `IDAT`.

## How It Works

Every PNG chunk shares the exact same four-field binary layout:

```text
+------------------+------------------+------------------------+------------------+
|  Length (4 B)    |  Type (4 ASCII)  |  Chunk Data (Length B) |  CRC-32 (4 B)    |
+------------------+------------------+------------------------+------------------+
                     \_________________ CRC computed over _________________/
```

- **Length:** 4-byte big-endian unsigned integer giving the byte count of the `Data` field only.
- **Type:** 4 ASCII letters. The first letter's case matters: uppercase (`IHDR`, `IDAT`, `IEND`) means **critical**, while lowercase (`tEXt`, `sRGB`, `fLaG`) means **ancillary** and safe for viewers to skip.
- **Data:** Raw or zlib-compressed bytes belonging to the chunk.
- **CRC-32:** A 4-byte cyclic redundancy check computed over `Type + Data`.

This checksum creates a classic forensic trick. If someone shrinks an image's height in `IHDR` without recomputing the CRC, strict decoders flag a **CRC mismatch**—and brute-forcing width/height pairs until the computed CRC matches the stored `IHDR` CRC recovers the original hidden dimensions without guessing.

## How to Detect It

1. **List all chunks and verify CRCs:** Run a structural validator to surface unknown ancillary chunk names, extra `IDAT` blocks, trailing bytes after `IEND`, or invalid CRC-32 values.
2. **Inspect text chunks:** Check `tEXt`, `zTXt` (zlib-compressed), and `iTXt` (UTF-8) payloads for readable strings or encoded flags.
3. **Compare `IHDR` against `IDAT`:** When `IHDR` fails its CRC check or `IDAT` contains more decompressed scanlines than the declared height, recompute valid `(width, height)` values that satisfy the stored `IHDR` CRC-32 and re-render the image.

## Which Tartarus Tool Finds It

In the **TARTARUS** analysis pipeline, PNG chunk and CRC anomalies are surfaced by:

- **`pngcheck`** (structural chunk listing, unknown ancillary chunk detection, and per-chunk CRC-32 verification),
- **`exiftool` and `strings`** (extracting plaintext `tEXt`/`iTXt` metadata and hidden ASCII payloads), and
- **`binwalk`** (detecting embedded archives or extra data appended past the `IEND` chunk).

## Sources

- [HackTricks – Stego Tricks](https://book.hacktricks.xyz/crypto-and-stego/stego-tricks)
- [CTF101 – Forensics & Image Formats](https://ctf101.org/)
- W3C Portable Network Graphics (PNG) Specification — Chunk Layout and CRC Algorithm
