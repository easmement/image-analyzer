"""`python -m image_analyzer`: the same as the `image-analyzer` script, without its .exe launcher
(which Windows Smart App Control blocks, because it isn't signed)."""

from image_analyzer import main

main()
