---
title: LSB Steganography
slug: lsb-steganography
tags: [steganography, lsb, image]
---
# lsb steganography

## 1. What is lsb steganography?

lsb means significant bit. It is a trick for hiding notes inside pictures. The basic thought is to make tweaks to the image so we can stash info away without any change you would spot by eye.
put simply, we take a picture and use it to carry a hidden note while it still looks the same.

## 2. How does it work?

a colour picture is built from dots called pixels. Every pixel holds three colour numbers: red, green and blue. Each of these numbers takes up 8 bits.
lsb steganography borrows the last bit of these numbers to stash a note.
the steps are pretty easy:
- first, we turn the note into 0s and 1s.
- next, we swap the bits of the pixel numbers for these bits.
- we keep going until the whole note is tucked away.
- after that, we end up with a picture that looks nearly the same as the old one.
the shifts are so tiny that you would struggle to catch them by staring at the picture.

## 3. Example

let us walk through a case:
original: 11001010 (202)
modified: 11001011 (203)
here you can see only the final bit flipped from 0 to 1. So the number moves from 202 to 203, a gap of 1.
that tiny shift makes no real difference to the colour. This is how we slip info into a picture without changing how it looks.

## 4. How to detect it?

lsb may be a way to hide things, but there are ways to tell if a picture holds a secret note.
a few usual tricks are:
- peeking at the bits of pixel numbers to spot hidden info.
- studying single bit layers to catch odd patterns.
- stitching the pulled bits back together to rebuild the hidden note.
- running stats checks to look for strange shifts in the picture.
these tricks can help us uncover data tucked inside a picture.

## 5. Tartarus detection tool

artarus is a steganalysis platform under development
an lsb analyzer or bit-plane analysis tool could detect hidden information by examining the least significant bits of pixel values

## 6.

lsb is a way to hide info inside pictures. It is simple to grasp. Does not make changes you would notice. Still, it comes with some spots. If we resize or squeeze a picture, the hidden note can get. Lost.
that is why png pictures are usually favoured over jpeg ones for lsb steganography.

## 7. Sources

1. Hacktricks: https://book.hacktricks.xyz/crypto-and-stego/stego-tricks
2. Ctf101: https://ctf101.org/
