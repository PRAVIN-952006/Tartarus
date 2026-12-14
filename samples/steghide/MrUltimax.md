## Embedding file into image for OpenCode 2026

In this, I have used steghide to embed a text into an image.

Command used for embedding:
```powershell
steghide embed -cf MrUltimax.jpg -ef text.txt
```

A passphase is used for protecting the file. Passphase for extracting file is "doushta"

Command used for Extraction:
```powershell
steghide extract -f MrUltimax.jpg
```

Thanks to Opencode Community for this opportunity to help me learn.