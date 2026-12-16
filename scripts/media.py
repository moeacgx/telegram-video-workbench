"""Generate the original illustrated fixtures locally (Pillow + FFmpeg)."""
from pathlib import Path
from random import Random
from math import sin, pi
import subprocess
from PIL import Image, ImageDraw, ImageFont

root = Path(__file__).resolve().parents[1]
out = root / 'src' / 'media'
out.mkdir(parents=True, exist_ok=True)
W, H = 640, 360
palettes = [('#42647d','#f1bd9d','#9eafb8','#577486','#203e51'),('#263e50','#adced2','#879eac','#415e6d','#193441'),('#392d4c','#e7a690','#ae9baa','#635b77','#2e334e')]

def scene(i):
    r = Random(52+i)
    sky, glow, far, near, ink = palettes[i]
    img = Image.new('RGB',(W,H),sky)
    d = ImageDraw.Draw(img)
    from PIL.ImageColor import getrgb
    a,b = getrgb(sky),getrgb(glow)
    for y in range(H):
        d.line((0,y,W,y), tuple(round(x+(z-x)*min(y/230,1)) for x,z in zip(a,b)))
    sx = [485,185,494][i]
    d.ellipse((sx-27,60,sx+27,114),fill='#ffe4bb')
    for layer, color in enumerate((far,near,ink)):
        pts = [(x, 170+layer*47+int(27*sin(x/(42+layer*19)+i+layer)) + r.randrange(-24,24)) for x in range(-40,700,30)]
        d.polygon(pts+[(700,H),(-40,H)], fill=color)
        if layer<2:
            for (x,y),(xx,yy) in zip(pts,pts[1:]):
                d.polygon([(x,y),(xx,yy),(xx+10,yy+12),(x+13,y+8)],fill='#c5d4dc')
    d.polygon([(0,304),(110,295),(252,308),(341,300),(475,315),(640,290),(640,H),(0,H)], fill='#d8e4e9')
    d.polygon([(0,345),(175,326),(336,335),(459,319),(640,333),(640,H),(0,H)], fill='#b3c9d4')
    for j in range(38):
        x=r.randrange(W); y=r.randrange(275,361); h=r.randrange(12,62)
        if i==1 and 220<x<500: continue
        if i==2 and 110<x<365: continue
        d.line((x,y-h,x,y+3),fill=ink,width=2)
        for t in (0.45,.68,.88):
            k=h*t; d.polygon([(x,y-h+k*.32),(x-k*.25,y-h+k),(x+k*.25,y-h+k)],fill=ink)
    if i==1:
        d.rectangle((296,274,386,316),fill='#4a4b51'); d.polygon([(281,277),(337,246),(403,277)],fill='#ecf0ef'); d.rectangle((319,284,333,298),fill='#f3b174'); d.rectangle((350,284,364,298),fill='#f3b174')
    if i==2:
        d.polygon([(110,360),(171,321),(338,303),(300,325),(273,360)], fill='#718da1')
        for x,y in [(168,346),(225,333),(263,323)]: d.line((x,y,x+54,y-3),fill='#c2d6dd',width=1)
    return img

for i,(name,secs) in enumerate(zip(('ridge','cabin','river'),(12,14,16))):
    bg=scene(i); r=Random(21+i)
    snow=[(r.randrange(W),r.randrange(H),r.uniform(8,25),r.choice((1,1,2))) for _ in range(34)]
    args=['ffmpeg','-y','-v','error','-f','rawvideo','-pix_fmt','rgb24','-s',f'{W}x{H}','-r','15','-i','-','-c:v','libvpx-vp9','-b:v','0','-crf','36','-g','30','-pix_fmt','yuv420p',str(out/f'{name}.webm')]
    with subprocess.Popen(args, stdin=subprocess.PIPE) as proc:
        for n in range(secs*15):
            t=n/15; dx=n/(secs*15)*14
            frame=bg.transform((W,H),Image.Transform.AFFINE,(.965,0,dx,0,.965,3),Image.Resampling.BILINEAR)
            d=ImageDraw.Draw(frame)
            for x,y,v,size in snow:
                x=(x+t*v*.46)%W; y=(y+t*v)%H
                d.ellipse((x,y,x+size,y+size),fill='#ecf4f5')
            if not n: frame.save(out/f'{name}.jpg',quality=85)
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        if proc.wait(): raise SystemExit('FFmpeg failed')

poster = Image.new('RGB',(480,640),'#e5e8e5')
d=ImageDraw.Draw(poster)
d.rectangle((19,19,460,620),outline='#506271',width=2)
poster.paste(scene(0).resize((420,236)),(30,245))
font_path=Path('C:/Windows/Fonts/msyh.ttc')
hero=ImageFont.truetype(str(font_path),64) if font_path.exists() else ImageFont.load_default(size=40)
d.text((40,82),'冬日外景' if font_path.exists() else 'Winter Exteriors',font=hero,fill='#243748')
d.text((43,180),'FIELD NOTES  /  THREE WINTER SCENES',font=ImageFont.load_default(size=17),fill='#405467')
d.line((40,525,440,525),fill='#506271',width=1)
d.text((43,548),'01  RIDGE     02  CABIN     03  RIVER',font=ImageFont.load_default(size=16),fill='#405467')
poster.save(root/'public'/'winter-poster.jpg',quality=90)
