# ai-cap

Crop a folder of images and caption them for training. Double-click `start.bat`.

1. Choose a folder and the format: bbox (Ideogram 4 JSON, boxes as y1,x1,y2,x2) or captions (TXT).
2. Drag each crop (double-click resets it). **Settings** has the largest size, WebP quality, folder name, prompt and llama-server options.
3. After Confirm, `Captions-HH-MM` appears inside the folder with a webp and a caption per image.
4. Review: click a box to edit its caption and type, drag it, delete it, or draw a new one. **Save** writes your edits to the same files.

For a Text box the first line is the exact words (`\n` for a line break) and the rest is the description.

Needs Python with `pillow` and `pillow-heif`, llama.cpp and Qwen3-VL 32B; their paths are in Settings, under llama-server.
The default prompts are `prompt-bbox.txt` (from [ai-toolkit](https://github.com/ostris/ai-toolkit), MIT) and `prompt-captions.txt`.
