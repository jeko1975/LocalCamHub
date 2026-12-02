# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pre-elaborazione dei fotogrammi prima del worker targhe.

Funzioni pure su Pillow, senza I/O ne' stato: il worker e i modelli restano quelli
di produzione (accettano qualunque JPEG). Ogni trasformazione e' dietro un'opzione di
``PrepOptions`` ed e' spenta di default; i numeri che giustificano le impostazioni
consigliate stanno in ``docs/integration/plate-frame-prep.md``.

Trasformazioni disponibili:

* secondo passaggio: ritaglio con margine intorno al box restituito dal worker,
  ingrandito a una larghezza utile, da rimandare al worker come nuova immagine;
  il ritaglio si puo' prendere da un fotogramma a risoluzione piena (4K) anche
  quando il primo passaggio lavora sul fotogramma ridotto a 1920 px;
* contrasto/nitidezza adattivi per scene scure o poco contrastate;
* scelta del fotogramma migliore in una finestra (nitidezza e dimensione del box).
"""
from dataclasses import dataclass
from io import BytesIO
import math

from PIL import Image, ImageFilter, ImageOps, ImageStat

MAX_SIDE = 4096          # limite del worker per lato
MAX_JPEG_BYTES = 3 * 1024 ** 2  # limite del worker per l'immagine decodificata dal base64
ENHANCE_MODES = ('off', 'auto', 'always')


@dataclass(frozen=True)
class PrepOptions:
    """Opzioni della pre-elaborazione. I default lasciano il flusso invariato."""
    # Secondo passaggio sul ritaglio ingrandito dei candidati del primo passaggio.
    second_pass: bool = False
    second_pass_below: float = 1.0     # rianalizza solo candidati con confidenza < soglia
    second_pass_max_crops: int = 4     # costo massimo per fotogramma (chiamate extra al worker)
    margin_x: float = 0.6              # margine per lato, in frazioni della larghezza del box
    margin_y: float = 1.2              # margine per lato, in frazioni dell'altezza del box
    crop_aspect: float = 2.0           # larghezza/altezza minima del ritaglio (contesto verticale)
    target_width: int = 640            # larghezza del ritaglio inviato al worker
    max_upscale: float = 4.0           # ingrandimento massimo rispetto ai pixel sorgente
    # Contrasto/nitidezza sul ritaglio: 'off', 'auto' (solo scene scure/piatte) o 'always'.
    enhance: str = 'off'
    # Scelta del fotogramma migliore per finestra (richiede un'estrazione piu' fitta).
    best_frame: bool = False
    best_frame_window: float = 1.0     # secondi

    def __post_init__(self):
        if type(self.second_pass) is not bool or type(self.best_frame) is not bool:
            raise ValueError('Opzioni di pre-elaborazione non valide.')
        if self.enhance not in ENHANCE_MODES:
            raise ValueError('Modalita di miglioramento non valida.')
        checks = (
            (self.second_pass_below, 0.0, 1.0), (self.margin_x, 0.0, 10.0), (self.margin_y, 0.0, 10.0),
            (self.crop_aspect, 0.5, 8.0), (self.max_upscale, 1.0, 16.0), (self.best_frame_window, 0.1, 60.0),
        )
        for value, low, high in checks:
            if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
                raise ValueError('Opzioni di pre-elaborazione fuori intervallo.')
        if type(self.target_width) is not int or not 64 <= self.target_width <= MAX_SIDE:
            raise ValueError('Larghezza del ritaglio non valida.')
        if type(self.second_pass_max_crops) is not int or not 0 <= self.second_pass_max_crops <= 32:
            raise ValueError('Numero di ritagli non valido.')

    @property
    def active(self):
        return self.second_pass or self.best_frame or self.enhance != 'off'


# Impostazioni consigliate dalla misura sui video reali (vedi documento di integrazione):
# solo il secondo passaggio, margine stretto, ritaglio dal fotogramma a risoluzione piena.
RECOMMENDED = PrepOptions(second_pass=True, second_pass_below=0.8, second_pass_max_crops=4,
                          margin_x=0.25, margin_y=0.5, crop_aspect=2.0, target_width=640, max_upscale=4.0)


@dataclass(frozen=True)
class CropMapping:
    """Posizione del ritaglio nel fotogramma sorgente, per riportare i box indietro."""
    left: int
    top: int
    width: int        # pixel sorgente del ritaglio
    height: int
    source_width: int
    source_height: int

    def to_source(self, box):
        """Box normalizzato nel ritaglio -> box normalizzato nel fotogramma sorgente."""
        x1, y1, x2, y2 = _valid_box(box)
        return [
            (self.left + x1 * self.width) / self.source_width,
            (self.top + y1 * self.height) / self.source_height,
            (self.left + x2 * self.width) / self.source_width,
            (self.top + y2 * self.height) / self.source_height,
        ]


def _valid_box(box):
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError('Box non valido.')
    values = []
    for value in box:
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError('Box non valido.')
        values.append(float(value))
    x1, y1, x2, y2 = values
    if x2 <= x1 or y2 <= y1:
        raise ValueError('Box non valido.')
    return x1, y1, x2, y2


# --- codifica ---------------------------------------------------------------

def decode(jpeg):
    """JPEG -> immagine RGB; rifiuta dimensioni che il worker non accetterebbe."""
    if not isinstance(jpeg, (bytes, bytearray)) or not jpeg:
        raise ValueError('Immagine non valida.')
    image = Image.open(BytesIO(jpeg))
    if image.width > MAX_SIDE * 2 or image.height > MAX_SIDE * 2:
        raise ValueError('Immagine troppo grande.')
    return image.convert('RGB')


def encode(image, quality=92, max_bytes=MAX_JPEG_BYTES):
    """Immagine -> JPEG entro il limite del worker, riducendo la qualita' se serve."""
    if image.width > MAX_SIDE or image.height > MAX_SIDE:
        raise ValueError('Immagine oltre il limite del worker.')
    for attempt in (quality, 85, 75, 60):
        if attempt > quality:
            continue
        buffer = BytesIO()
        image.convert('RGB').save(buffer, 'JPEG', quality=attempt, optimize=False)
        data = buffer.getvalue()
        if len(data) <= max_bytes:
            return data
    raise ValueError('Immagine oltre il limite del worker.')


def downscale(image, max_width=1920):
    """Riduzione per il primo passaggio, come lo ``scale=min(1920,iw)`` di FFmpeg."""
    if image.width <= max_width:
        return image
    height = max(2, round(image.height * max_width / image.width / 2) * 2)
    return image.resize((max_width, height), Image.Resampling.BICUBIC)


# --- secondo passaggio ------------------------------------------------------

def context_region(box, size, margin_x=0.6, margin_y=1.2, aspect=2.0):
    """Regione in pixel (left, top, right, bottom) intorno a un box normalizzato.

    Il margine da' al detector contesto sufficiente a ritrovare la targa; il rapporto
    minimo larghezza/altezza evita ritagli troppo bassi, che il detector (quadrato,
    384 px con letterbox) vedrebbe schiacciati.
    """
    x1, y1, x2, y2 = _valid_box(box)
    width, height = size
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        raise ValueError('Dimensione non valida.')
    bw = (x2 - x1) * width
    bh = (y2 - y1) * height
    cx = (x1 + x2) / 2 * width
    cy = (y1 + y2) / 2 * height
    cw = bw * (1 + 2 * margin_x)
    ch = max(bh * (1 + 2 * margin_y), cw / aspect)
    cw = max(cw, ch * min(aspect, 1.0))  # mai piu' alto che largo oltre 1:1
    cw = min(cw, width)
    ch = min(ch, height)
    left = int(round(min(max(cx - cw / 2, 0), width - cw)))
    top = int(round(min(max(cy - ch / 2, 0), height - ch)))
    right = min(width, max(left + 1, int(round(left + cw))))
    bottom = min(height, max(top + 1, int(round(top + ch))))
    return left, top, right, bottom


def crop_for_ocr(image, box, options=PrepOptions()):
    """Ritaglia intorno al box (normalizzato rispetto a ``image``) e ingrandisce.

    ``image`` puo' essere il fotogramma a risoluzione piena: il box resta normalizzato,
    quindi un box trovato sul fotogramma ridotto si applica senza conversioni.
    Restituisce ``(ritaglio, CropMapping)``.
    """
    left, top, right, bottom = context_region(box, image.size, options.margin_x, options.margin_y, options.crop_aspect)
    crop = image.crop((left, top, right, bottom))
    scale = min(options.target_width / crop.width, options.max_upscale)
    scale = min(scale, MAX_SIDE / crop.width, MAX_SIDE / crop.height)
    if abs(scale - 1) > 1e-6:
        crop = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.LANCZOS)
    return crop, CropMapping(left, top, right - left, bottom - top, image.width, image.height)


def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def second_pass_candidates(items, options=PrepOptions()):
    """Indici degli item del primo passaggio da rianalizzare sul ritaglio.

    Solo item con box valido e confidenza sotto ``second_pass_below``; i box quasi
    coincidenti (IoU >= 0.5) contano una volta; al massimo ``second_pass_max_crops``,
    a partire dai box piu' grandi (quelli con piu' pixel da recuperare).
    """
    if not options.second_pass:
        return []
    chosen = []
    ranked = []
    for index, item in enumerate(items if isinstance(items, list) else []):
        if not isinstance(item, dict):
            continue
        try:
            box = _valid_box(item.get('box'))
        except ValueError:
            continue
        score = item.get('confidence')
        if type(score) not in (int, float) or not math.isfinite(score) or score >= options.second_pass_below:
            continue
        ranked.append(((box[2] - box[0]) * (box[3] - box[1]), index, box))
    for _, index, box in sorted(ranked, key=lambda row: (-row[0], row[1])):
        if len(chosen) >= options.second_pass_max_crops:
            break
        if any(_iou(box, other) >= 0.5 for _, other in chosen):
            continue
        chosen.append((index, box))
    return [index for index, _ in chosen]


def split_frame(jpeg, first_pass_width=1920, quality=90):
    """Fotogramma a risoluzione piena -> (JPEG per il primo passaggio, immagine piena).

    Con FFmpeg senza ``scale`` il primo passaggio resta a 1920 px come oggi, mentre
    il secondo ritaglia dai pixel nativi della telecamera (4K sulle camere misurate).
    """
    full = decode(jpeg)
    small = downscale(full, first_pass_width)
    return (jpeg if small is full and len(jpeg) <= MAX_JPEG_BYTES else encode(small, quality)), full


NATIVE_JPEG_BYTES = 8 * 1024 ** 2  # limite del worker per ``image_hr``


def native_pair(jpeg, first_pass_width=1920, quality=90):
    """Fotogramma nativo da FFmpeg -> ``(jpeg_ridotto, jpeg_nativo_o_None)``.

    E' la pipeline di produzione con un worker che dichiara ``image_hr``: il JPEG
    ridotto (al massimo ``first_pass_width`` px) va al detector ed e' anche quello
    salvato come fotogramma completo (limite 3 MB); il JPEG nativo, invariato, va in
    ``image_hr`` e da li' il worker legge i pixel del ritaglio per l'OCR. Il nativo
    torna ``None`` quando non c'e' niente da guadagnare (sorgente gia' entro 1920 px)
    o quando il worker lo rifiuterebbe (lato oltre 4096 px o file oltre 8 MB).

    La riduzione usa la scalatura DCT del decoder JPEG (``draft``): un 4K si decodifica
    direttamente a 1920x1080, senza passare dai pixel pieni.
    """
    if not isinstance(jpeg, (bytes, bytearray)) or not jpeg:
        raise ValueError('Immagine non valida.')
    try:
        with Image.open(BytesIO(jpeg)) as source:
            if source.format != 'JPEG':
                raise ValueError('Immagine non valida.')
            width, height = source.size
            if width > MAX_SIDE * 2 or height > MAX_SIDE * 2 or width < 1 or height < 1:
                raise ValueError('Immagine troppo grande.')
            if width <= first_pass_width:
                if len(jpeg) > MAX_JPEG_BYTES:
                    raise ValueError('Immagine oltre il limite del worker.')
                return bytes(jpeg), None
            target = (first_pass_width, max(2, round(height * first_pass_width / width / 2) * 2))
            source.draft('RGB', target)
            small = source.convert('RGB')
            if small.size != target:
                small = small.resize(target, Image.Resampling.BICUBIC)
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError('Immagine non valida.') from error
    reduced = encode(small, quality)
    native = bytes(jpeg) if width <= MAX_SIDE and height <= MAX_SIDE and len(jpeg) <= NATIVE_JPEG_BYTES else None
    return reduced, native


def second_pass_requests(full_image, items, options=PrepOptions(), quality=92):
    """Richieste del secondo passaggio: lista di ``(indice, jpeg, CropMapping)``.

    ``items`` sono quelli restituiti dal worker sul primo passaggio (box normalizzati,
    quindi validi anche su ``full_image`` a risoluzione piena). Il chiamante manda ogni
    JPEG al worker senza ``roi`` e senza ``_historical_detail`` e passa la risposta a
    ``merge_second_pass``.
    """
    requests = []
    for index in second_pass_candidates(items, options):
        crop, mapping = crop_for_ocr(full_image, items[index]['box'], options)
        crop = enhance(crop, options.enhance)
        requests.append((index, encode(crop, quality), mapping))
    return requests


def merge_second_pass(first, index, second, mapping):
    """Sceglie fra l'item ``first[index]`` e gli item del secondo passaggio.

    Il secondo passaggio vince solo con confidenza maggiore; il suo box viene riportato
    nel fotogramma sorgente. Restituisce un nuovo item (dict) senza modificare gli input.
    """
    original = dict(first[index])
    best = original
    for item in second if isinstance(second, list) else []:
        if not isinstance(item, dict):
            continue
        score = item.get('confidence')
        if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
            continue
        try:
            box = mapping.to_source(item.get('box'))
        except ValueError:
            continue
        if score > best.get('confidence', 0):
            best = {**item, 'box': [min(1.0, max(0.0, v)) for v in box], 'second_pass': True}
    return best


# --- contrasto e nitidezza --------------------------------------------------

def luma_stats(image):
    """(media, percentile 2, percentile 98) della luminanza 0..255."""
    histogram = image.convert('L').histogram()
    total = sum(histogram)
    if not total:
        return 0.0, 0, 0
    mean = sum(value * count for value, count in enumerate(histogram)) / total

    def percentile(fraction):
        target = fraction * total
        running = 0
        for value, count in enumerate(histogram):
            running += count
            if running >= target:
                return value
        return 255
    return mean, percentile(0.02), percentile(0.98)


def needs_enhance(image, dark_mean=80.0, flat_range=110):
    """Vero per scene scure (notte) o piatte (nebbia, IR slavato)."""
    mean, low, high = luma_stats(image)
    return mean < dark_mean or high - low < flat_range


def enhance(image, mode='auto', cutoff=1.0, sharpen=True):
    """Contrasto adattivo (autocontrast che preserva i toni) e maschera di contrasto.

    In modalita' 'auto' l'immagine torna invariata se non e' scura o piatta.
    Nelle scene scure si aggiunge una correzione gamma che schiarisce le ombre.
    """
    if mode not in ENHANCE_MODES:
        raise ValueError('Modalita di miglioramento non valida.')
    if mode == 'off' or (mode == 'auto' and not needs_enhance(image)):
        return image
    mean, _, _ = luma_stats(image)
    result = ImageOps.autocontrast(image, cutoff=cutoff, preserve_tone=True)
    if mean < 60:
        gamma = 0.7
        table = [round(255 * (value / 255) ** gamma) for value in range(256)]
        result = result.point(table * len(result.getbands()))
    if sharpen:
        result = result.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=3))
    return result


# --- scelta del fotogramma --------------------------------------------------

_LAPLACIAN = ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128)


def sharpness(image, box=None):
    """Varianza del laplaciano (sulla regione del box, se dato): piu' alta = piu' nitida."""
    gray = image.convert('L')
    if box is not None:
        x1, y1, x2, y2 = _valid_box(box)
        region = (int(x1 * gray.width), int(y1 * gray.height), max(int(x1 * gray.width) + 3, int(math.ceil(x2 * gray.width))), max(int(y1 * gray.height) + 3, int(math.ceil(y2 * gray.height))))
        gray = gray.crop(region)
    if gray.width < 3 or gray.height < 3:
        return 0.0
    return float(ImageStat.Stat(gray.filter(_LAPLACIAN)).var[0])


def frame_quality(image, items):
    """Punteggio del fotogramma: per il miglior box, area in pixel x nitidezza locale.

    Senza box validi il fotogramma vale 0: la finestra sceglie allora il successivo.
    """
    best = 0.0
    for item in items if isinstance(items, list) else []:
        try:
            box = _valid_box(item.get('box') if isinstance(item, dict) else None)
        except ValueError:
            continue
        area = (box[2] - box[0]) * image.width * (box[3] - box[1]) * image.height
        best = max(best, math.sqrt(area) * math.sqrt(sharpness(image, box)))
    return best


def best_in_windows(samples, window=1.0):
    """Da ``[(secondi, qualita', chiave), ...]`` la chiave migliore per finestra.

    Finestre consecutive di ``window`` secondi a partire da 0; in parita' vince il
    campione piu' vicino al centro della finestra, poi il primo. Ordine di uscita
    per finestra crescente.
    """
    if type(window) not in (int, float) or not math.isfinite(window) or window <= 0:
        raise ValueError('Finestra non valida.')
    best = {}
    for when, quality, key in samples:
        if type(when) not in (int, float) or not math.isfinite(when) or when < 0:
            raise ValueError('Istante non valido.')
        slot = int(when // window)
        centre = abs(when - (slot + 0.5) * window)
        rank = (float(quality), -centre)
        if slot not in best or rank > best[slot][0]:
            best[slot] = (rank, key)
    return [best[slot][1] for slot in sorted(best)]
