"""Writes small .pptx files by hand: slides with notes, a comment, or hidden."""
# ruff: noqa

import io
import zipfile


P='xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
R="http://schemas.openxmlformats.org/officeDocument/2006/relationships"; H='<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
CT="application/vnd.openxmlformats-officedocument.presentationml."
def rels(*x): return H+'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'+''.join(f'<Relationship Id="rId{i}" Type="{R}/{k}" Target="{t}"/>' for i,(k,t) in enumerate(x,1))+'</Relationships>'
def shape(text,ph='',i=2,y=500000): return f'<p:sp><p:nvSpPr><p:cNvPr id="{i}" name="s{i}"/><p:cNvSpPr/><p:nvPr>{ph}</p:nvPr></p:nvSpPr><p:spPr><a:xfrm><a:off x="500000" y="{y}"/><a:ext cx="8000000" cy="1000000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody><a:bodyPr/><a:p><a:r><a:rPr lang="en-US"/><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>'
def tree(b): return '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'+b+'</p:spTree></p:cSld>'
MAP='<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
THEME=H+'<a:theme '+P.split(' xmlns:r')[0]+' name="t"><a:themeElements><a:clrScheme name="c">'+''.join(f'<a:{n}><a:srgbClr val="{v}"/></a:{n}>' for n,v in zip("dk1 lt1 dk2 lt2 accent1 accent2 accent3 accent4 accent5 accent6 hlink folHlink".split(),"000000 FFFFFF 000000 FFFFFF 112233 223344 334455 445566 556677 667788 0000FF 800080".split()))+'</a:clrScheme><a:fontScheme name="f"><a:majorFont><a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont><a:minorFont><a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme><a:fmtScheme name="m"><a:fillStyleLst>'+'<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'*3+'</a:fillStyleLst><a:lnStyleLst>'+'<a:ln><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'*3+'</a:lnStyleLst><a:effectStyleLst>'+'<a:effectStyle><a:effectLst/></a:effectStyle>'*3+'</a:effectStyleLst><a:bgFillStyleLst>'+'<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'*3+'</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>'
def deck(slides):
    """slides: (text, notes, hidden, comment)"""
    n=len(slides); any_c=any(s[3] for s in slides); f={}
    over=[("/ppt/presentation.xml","presentation.main"),("/ppt/slideMasters/slideMaster1.xml","slideMaster"),("/ppt/slideLayouts/slideLayout1.xml","slideLayout"),("/ppt/notesMasters/notesMaster1.xml","notesMaster")]
    ids=''
    prels=[("slideMaster","slideMasters/slideMaster1.xml"),("notesMaster","notesMasters/notesMaster1.xml"),("theme","theme/theme1.xml")]
    if any_c: prels.append(("commentAuthors","commentAuthors.xml")); over.append(("/ppt/commentAuthors.xml","commentAuthors")); f["ppt/commentAuthors.xml"]=H+f'<p:cmAuthorLst {P}><p:cmAuthor id="0" name="Ann Lee" initials="AL" lastIdx="9" clrIdx="0"/></p:cmAuthorLst>'
    for i,(text,notes,hidden,comment) in enumerate(slides,1):
        prels.append(("slide",f"slides/slide{i}.xml")); ids+=f'<p:sldId id="{255+i}" r:id="rId{len(prels)}"/>'
        over.append((f"/ppt/slides/slide{i}.xml","slide")); r=[("slideLayout","../slideLayouts/slideLayout1.xml")]
        f[f"ppt/slides/slide{i}.xml"]=H+f'<p:sld {P}{" show=\"0\"" if hidden else ""}>{tree(shape(text))}</p:sld>'
        if notes:
            r.append(("notesSlide",f"../notesSlides/notesSlide{i}.xml")); over.append((f"/ppt/notesSlides/notesSlide{i}.xml","notesSlide"))
            f[f"ppt/notesSlides/notesSlide{i}.xml"]=H+f'<p:notes {P}>{tree(shape(notes,"<p:ph type=\"body\" idx=\"1\"/>",3,5000000))}</p:notes>'
            f[f"ppt/notesSlides/_rels/notesSlide{i}.xml.rels"]=rels(("notesMaster","../notesMasters/notesMaster1.xml"),("slide",f"../slides/slide{i}.xml"))
        if comment:
            r.append(("comments",f"../comments/comment{i}.xml")); over.append((f"/ppt/comments/comment{i}.xml","comments"))
            f[f"ppt/comments/comment{i}.xml"]=H+f'<p:cmLst {P}><p:cm authorId="0" dt="2025-03-01T09:00:00.000" idx="1"><p:pos x="10" y="10"/><p:text>{comment}</p:text></p:cm></p:cmLst>'
        f[f"ppt/slides/_rels/slide{i}.xml.rels"]=rels(*r)
    f["ppt/presentation.xml"]=H+f'<p:presentation {P}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst><p:notesMasterIdLst><p:notesMasterId r:id="rId2"/></p:notesMasterIdLst><p:sldIdLst>{ids}</p:sldIdLst><p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>'
    f["ppt/_rels/presentation.xml.rels"]=rels(*prels)
    f["ppt/slideMasters/slideMaster1.xml"]=H+f'<p:sldMaster {P}>{tree("")}{MAP}<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>'
    f["ppt/slideMasters/_rels/slideMaster1.xml.rels"]=rels(("slideLayout","../slideLayouts/slideLayout1.xml"),("theme","../theme/theme1.xml"))
    f["ppt/slideLayouts/slideLayout1.xml"]=H+f'<p:sldLayout {P} type="blank">{tree("")}</p:sldLayout>'
    f["ppt/slideLayouts/_rels/slideLayout1.xml.rels"]=rels(("slideMaster","../slideMasters/slideMaster1.xml"))
    f["ppt/notesMasters/notesMaster1.xml"]=H+f'<p:notesMaster {P}>{tree("")}{MAP}</p:notesMaster>'
    f["ppt/notesMasters/_rels/notesMaster1.xml.rels"]=rels(("theme","../theme/theme1.xml"))
    f["ppt/theme/theme1.xml"]=THEME
    f["_rels/.rels"]=rels(("officeDocument","ppt/presentation.xml"))
    f["[Content_Types].xml"]=H+'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'+''.join(f'<Override PartName="{a}" ContentType="{CT}{b}+xml"/>' for a,b in over)+'</Types>'
    b=io.BytesIO()
    with zipfile.ZipFile(b,'w',zipfile.ZIP_DEFLATED) as z:
        for k,v in f.items(): z.writestr(k,v)
    return b.getvalue()
