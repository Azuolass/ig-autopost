"""Measure contiguous, flat black borders on the actual first JPEG."""
from PIL import Image, ImageStat


def borders(path):
    with Image.open(path) as src:
        im = src.convert("L").resize((200, 200), Image.Resampling.BOX)
    margins = []
    for _ in range(4):
        base = ImageStat.Stat(im.crop((0, 0, 200, 4))).mean[0]
        width = 0
        for y in range(0, 100, 2):
            band = ImageStat.Stat(im.crop((0, y, 200, y + 2)))
            if band.mean[0] > 34 or abs(band.mean[0] - base) > 4 or band.stddev[0] > 2.2:
                break
            width += 1
        margins.append(width)
        im = im.transpose(Image.Transpose.ROTATE_90)
    for a,b,names in [(0,2,("viršus","apačia")), (1,3,("dešinė","kairė"))]:
        if min(margins[a], margins[b]) >= 12 or max(margins[a], margins[b]) >= 25:
            return dict(zip(names, (margins[a], margins[b])))
    return {}
