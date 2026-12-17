---
title: EXIF and Metadata
slug: exif-and-metadata
tags: [exif, metadata, image, forensics]
---

# EXIF and Metadata

## What is it?

Metadata is extra information about a file. In a photo, it can be camera name, phone model, date, time, image size and sometimes GPS location.

EXIF is a standard for storing this information inside image files. When we take a photo from phone, some details are saved automatically.

In steganography, a person can hide a secret message in metadata. Normal person will not see it when opening the image.

## How does it work?

Camera or phone adds metadata when photo is clicked. This data is stored in different fields inside the file.

A person can change these fields or add secret text in fields like `ImageDescription`, `UserComment` or `Copyright`.

```text
Image File
    |
    +-- Image Data (pixels)
    |
    +-- Metadata (EXIF tags)
            |
            +-- Camera
            +-- Date
            +-- GPS
            +-- Hidden message
```

Image looks same from outside, but message is inside file data.

## Example

Suppose a photo name is `photo.jpg`. It looks normal, but metadata can have secret text.

```text
File Name    : photo.jpg
Camera Model : Samsung Galaxy
Date Taken   : 2026:12:10
Image Width  : 1920
Image Height : 1080
User Comment : The secret is TARTARUS
GPS Position : 28.6139, 77.2090
```

Here secret is not on photo. It is in metadata.

## How to detect it?

We can check metadata with ExifTool.

```bash
exiftool photo.jpg
```

Then check output carefully. Look for strange comment, hidden text, GPS, wrong date or any field that looks odd.

We can also check only comment fields:

```bash
exiftool -Comment -UserComment -ImageDescription photo.jpg
```

But odd metadata does not always mean steganography. Metadata can be changed or removed, so we should verify properly.

## Tartarus tool

Tartarus is made to find hidden messages in images. It checks metadata also. So if message is hidden in EXIF comment, Tartarus can help to find it. In `samples/exif` folder there are examples of this type.

## Sources

- https://github.com/opencodeiiita/Tartarus
- https://exiftool.org/
- https://en.wikipedia.org/wiki/Exif
