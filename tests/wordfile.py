"""Writes small .docx files by hand: comments, tracked changes, hidden text, fields."""
# ruff: noqa

import io
import zipfile

H='<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'; O="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
N=f'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="{O}"'
r=lambda t,pr='':f'<w:r>{"<w:rPr>"+pr+"</w:rPr>" if pr else ""}<w:t xml:space="preserve">{t}</w:t></w:r>'
A='w:author="Ann Lee" w:date="2019-03-01T00:00:00Z"'
para=lambda x,pr='':f'<w:p>{"<w:pPr>"+pr+"</w:pPr>" if pr else ""}{x}</w:p>'
fld=lambda c,v:f'<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve"> {c} </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>{r(v)}<w:r><w:fldChar w:fldCharType="end"/></w:r>'
dl=lambda i,t:f'<w:del w:id="{i}" {A}><w:r><w:delText xml:space="preserve">{t}</w:delText></w:r></w:del>'
ins=lambda i,t:f'<w:ins w:id="{i}" {A}>{r(t)}</w:ins>'
BODY=[para(r("PLAIN first line")),para(r("We will pay ")+dl(1,"DELETEDSUM")+ins(2,"INSERTEDSUM")+r(" in total.")),
 para('<w:commentRangeStart w:id="0"/>'+r("Commented sentence.")+'<w:commentRangeEnd w:id="0"/><w:r><w:commentReference w:id="0"/></w:r>'),
 para(r("Visible then ")+r("HIDDENTEXT",'<w:vanish/>')),para(r("HIDDENPARA",'<w:vanish/>'),'<w:rPr><w:vanish/></w:rPr>'),
 para(r("Dated ")+fld('DATE \\@ "MMMM d, yyyy"',"March 3, 2019")),para(r("File ")+fld('FILENAME',"Settlement draft.docx")),
 para(r("Note")+'<w:r><w:footnoteReference w:id="2"/></w:r>'),para(r("WHITETEXT",'<w:color w:val="FFFFFF"/>')),
 para(f'<w:moveFrom w:id="5" {A}>{r("MOVEDTEXT")}</w:moveFrom>'),para(f'<w:moveTo w:id="6" {A}>{r("MOVEDTEXT")}</w:moveTo>')]
document=lambda body:H+f'<w:document {N}><w:body>{"".join(body)}<w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr></w:body></w:document>'
com=H+f'<w:comments {N}><w:comment w:id="0" {A} w:initials="AL">{para(r("COMMENTTEXT"))}</w:comment></w:comments>'
fn=H+f'<w:footnotes {N}><w:footnote w:type="separator" w:id="0">{para("<w:r><w:separator/></w:r>")}</w:footnote><w:footnote w:type="continuationSeparator" w:id="1">{para("<w:r><w:continuationSeparator/></w:r>")}</w:footnote><w:footnote w:id="2">{para(r("FOOTNOTETEXT"))}</w:footnote></w:footnotes>'
W="application/vnd.openxmlformats-officedocument.wordprocessingml."
def build(body=None, styles='', settings=''):
    b=io.BytesIO(); z=zipfile.ZipFile(b,'w'); R='http://schemas.openxmlformats.org/package/2006/relationships'
    z.writestr("[Content_Types].xml",H+'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'+''.join(f'<Override PartName="/word/{a}.xml" ContentType="{W}{t}+xml"/>' for a,t in (("document","document.main"),("comments","comments"),("footnotes","footnotes"),("styles","styles"),("settings","settings")))+'</Types>')
    z.writestr("_rels/.rels",H+f'<Relationships xmlns="{R}"><Relationship Id="r1" Type="{O}/officeDocument" Target="word/document.xml"/></Relationships>')
    z.writestr("word/_rels/document.xml.rels",H+f'<Relationships xmlns="{R}"><Relationship Id="r1" Type="{O}/comments" Target="comments.xml"/><Relationship Id="r2" Type="{O}/footnotes" Target="footnotes.xml"/><Relationship Id="r3" Type="{O}/styles" Target="styles.xml"/><Relationship Id="r4" Type="{O}/settings" Target="settings.xml"/></Relationships>')
    z.writestr("word/document.xml",document(BODY if body is None else body)); z.writestr("word/comments.xml",com); z.writestr("word/footnotes.xml",fn); z.writestr("word/styles.xml",H+f'<w:styles {N}>{styles}</w:styles>'); z.writestr("word/settings.xml",H+f'<w:settings {N}>{settings}</w:settings>'); z.close(); return b.getvalue()
