from io import BytesIO
from shutil import copyfileobj
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image, ImageOps
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image as PDFImage, Paragraph, SimpleDocTemplate, Spacer

MAX_PHOTO = 20_000_000
MAX_PACKET = 49_000_000


def short_packet(items):
    if any(item['path'] for item in items):
        return None
    text = 'Построй чертёж по ТЗ ниже. Если данных не хватает, задай уточняющие вопросы.\n\n'
    text += '\n\n'.join(f'{i}. {item["text"]}' for i, item in enumerate(items, 1))
    return text if len(text.encode('utf-16-le')) // 2 <= 4096 else None


def save_pdf(source, destination):
    size = source.seek(0, 2)
    source.seek(0)
    if size > MAX_PHOTO or source.read(5) != b'%PDF-':
        raise ValueError('Неверный формат PDF')
    source.seek(max(0, size - 1024))
    if b'%%EOF' not in source.read():
        raise ValueError('Незавершённый PDF')
    source.seek(0)
    with destination.open('wb') as output:
        copyfileobj(source, output)


def normalize_image(source, destination):
    with Image.open(source, formats=['JPEG', 'PNG']) as img:
        if img.width * img.height > 36_000_000:
            raise ValueError('Изображение слишком большое')
        img = ImageOps.exif_transpose(img).convert('RGBA')
        background = Image.new('RGB', img.size, 'white')
        background.paste(img, mask=img.getchannel('A'))
        background.save(destination, 'PNG')


def build_pdf(items, font):
    pdfmetrics.registerFont(TTFont('TaskFont', font))
    stream = BytesIO()
    document = SimpleDocTemplate(stream, pagesize=A4, leftMargin=35, rightMargin=35,
                                 topMargin=35, bottomMargin=35, title='Техническое задание')
    body = ParagraphStyle('Body', fontName='TaskFont', fontSize=11, leading=15, spaceAfter=8)
    heading = ParagraphStyle('Heading', parent=body, fontSize=14, leading=19,
                             keepWithNext=True, textColor=colors.HexColor('#163755'))
    story = [Paragraph('Техническое задание', heading)]
    for i, item in enumerate(items, 1):
        story.append(Paragraph(f'Материал {i}' + (' — изображение' if item['path'] else ''), heading))
        if item['text']:
            story.append(Paragraph(escape(item['text']).replace('\n', '<br/>'), body))
        if item['path']:
            with Image.open(item['path']) as img:
                width, height = img.size
            scale = min((document.width - 14) / width, (document.height - 65) / height)
            # PDF keeps the source pixels; only the physical size on the page changes.
            story.append(PDFImage(str(Path(item['path'])), width * scale, height * scale))
        story.append(Spacer(1, 10))
    document.build(story)
    return stream.getvalue()


def packet_chunks(items, font):
    # Preserve vector drawings and page sizes without parsing user documents.
    pending = []
    for item in items:
        if item['path'] and Path(item['path']).suffix == '.pdf':
            if item['text']:
                pending.append({'text': 'К следующему PDF: ' + item['text'], 'path': None})
            if pending:
                yield from rendered_chunks(pending, font)
                pending = []
            yield Path(item['path']).read_bytes()
        else:
            pending.append(item)
    if pending:
        yield from rendered_chunks(pending, font)


def rendered_chunks(items, font):
    # Split big orders at item boundaries, not in the middle of a photo or message.
    pdf = build_pdf(items, font)
    if len(pdf) <= MAX_PACKET:
        yield pdf
    elif len(items) > 1:
        mid = len(items) // 2
        yield from rendered_chunks(items[:mid], font)
        yield from rendered_chunks(items[mid:], font)
    else:
        raise ValueError('Один материал не помещается в PDF Telegram')
