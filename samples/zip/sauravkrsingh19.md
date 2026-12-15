My original image was a simple PNG drawing I generated (a gradient landscape with a sun and mountains).
I wrote the flag (TARTARUS{z1p_4pp3nd3d_4ft3r_th3_png}) into a plain text file called flag.txt and compressed it into a ZIP archive.
I appended the raw ZIP bytes directly after the PNG data using simple byte concatenation.
The image still opens normally in any viewer because PNG decoders stop at the IEND chunk.
I verified recovery by running: python3 -c zipfile read on the sample, which printed the exact flag back.
