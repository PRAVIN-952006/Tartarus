I generated a 256x256 geometric PNG image from scratch using Python struct and zlib.
I inserted a PNG tEXt chunk with key Comment containing TARTARUS{chvnk_in_the_abyss_42} before IDAT.
I verified CRC-32 integrity and extracted the flag by parsing the PNG chunks in Python.
