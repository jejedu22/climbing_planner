"""Images des sorties et événements : contrôle, réencodage en JPEG, suppression des métadonnées.

Réencoder plutôt que stocker le fichier reçu supprime les métadonnées (dont la position GPS des
photos de téléphone) et neutralise les fichiers piégés (polyglottes, SVG avec script : refusés).
"""
import io
import warnings

from PIL import Image, ImageOps

MAX_BYTES = 8 * 1024 * 1024        # fichier reçu
MAX_PIXELS = 40_000_000            # garde-fou contre les « bombes de décompression »
MAX_SIDE = 1600                    # taille d'affichage
FORMATS = {"JPEG", "PNG", "WEBP", "GIF"}


class ImageError(ValueError):
    pass


def process(raw: bytes) -> tuple[bytes, int, int]:
    """Retourne (jpeg, largeur, hauteur) ou lève ImageError avec un message lisible."""
    if not raw:
        raise ImageError("Fichier vide.")
    if len(raw) > MAX_BYTES:
        raise ImageError("Image trop lourde (8 Mo maximum).")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(raw))
            if img.format not in FORMATS:
                raise ImageError("Format non accepté : JPEG, PNG, WebP ou GIF.")
            if img.width * img.height > MAX_PIXELS:
                raise ImageError("Image trop grande.")
            img.load()
    except ImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageError("Image trop grande.")
    except Exception:  # noqa: BLE001 - fichier illisible ou corrompu
        raise ImageError("Fichier illisible : envoyez une image JPEG, PNG, WebP ou GIF.")
    img = ImageOps.exif_transpose(img)          # respecte l'orientation des photos de téléphone
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.getchannel("A"))
        img = background
    else:
        img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=82, optimize=True, progressive=True)   # aucune métadonnée recopiée
    return out.getvalue(), img.width, img.height
