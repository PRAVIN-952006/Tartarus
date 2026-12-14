My original image was a png.
I wrote the flag (TARTERUS{48h15H3k7h357uN781k3R5}) into a plain text file called flag.txt and compressed it into a ZIP file.
I then appended the raw ZIP bytes directly after the PNG using cat.
I verified that the flag recovers cleanly by running unzip -p tejasv01.png flag.txt.
