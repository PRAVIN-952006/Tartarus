I generated a 512x320 night-sky and mountain PNG drawing from scratch in Python.
I saved TARTARUS{abyss_p0lygl0t_z1p_4ft3r_1end} inside flag.txt and packed it into a standard ZIP archive.
Then I appended the ZIP bytes directly after the PNG IEND chunk so image viewers still render the picture normally.
I verified extraction with both unzip -p and Python's zipfile module to confirm the flag comes back cleanly.
