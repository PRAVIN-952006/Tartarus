Maine apni image ko Python Pillow ka use karke PNG format mein convert kiya.

Uske baad maine PNG ke andar ek custom `tEXt` chunk insert kiya, jisme hidden flag store kiya gaya.

Chunk ka CRC-32 calculate kiya aur verify kiya ki saare PNG chunks ke CRC valid hain.

Finally, Python script se hidden `tEXt` chunk read karke flag extract kiyaa.
