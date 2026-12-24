# Search

Proton Faces exposes two search modes: **free-text** (zero-shot CLIP) and **face search by example** (ArcFace). Both run entirely locally.

![Search bar — type anything](../assets/screenshots/search-dog.png){ loading=lazy }

## Free-text search (CLIP)

Type anything into the search bar at the top of the page and press <kbd>Enter</kbd> (or click **Search**). The query is embedded by CLIP's text encoder into the same 512-d vector space as every indexed photo, then ranked by cosine similarity.

Queries work **in your own language**: "un chien sur la plage", "Hund im Schnee" or "torta di compleanno" find the same photos as their English equivalents. The image ships a multilingual text encoder (`clip-ViT-B-32-multilingual-v1`, 50+ languages) trained to land in the same vector space as CLIP, so photos indexed before the upgrade need no re-indexing. Set `SEARCH_MULTILINGUAL=0` to go back to the English-only CLIP text encoder.

### Choosing the model

`SEARCH_MODEL=siglip2` (on both the indexer and the app) swaps CLIP for Google's SigLIP 2 ViT-B/16, which is natively multilingual and much more precise. On a French benchmark (Crossmodal-3600: 3,600 photos from around the world, captioned in French) it found the right photo first for 68 % of the captions, against 31 % with CLIP + the multilingual encoder. For one-word queries, 15 of its top 20 results were right on average, against 10 with CLIP.

| | `clip` (default) | `siglip2` |
|---|---|---|
| Image encoding (1 CPU thread) | ~0.13 s / photo | ~0.42 s / photo |
| Query encoding | ~10 ms | ~0.1 s |
| RAM per app worker (text encoder) | ~0.2 GB | ~0.6 GB |
| Vectors | 512-d | 768-d |

Switching does not stop search. The indexer's `clip-backfill` thread re-embeds every thumbnail with the new model (about one night for 80k photos on an Intel N100), and search keeps using the previous model's vectors until the new ones cover 98 % of the photos. Progress is in `/api/status` under `search_index`. New photos are embedded once, on arrival, as before. The old vectors stay in the database, so switching back takes effect immediately.

### What works

| Query type | Backed by | Notes |
|---|---|---|
| `"dog"`, `"cat"`, `"beach"`, `"sunset"` | CLIP text–image similarity | Zero-shot, no per-photo labels needed |
| `"Lille"`, `"Paris"`, `"Berlin"` | GPS reverse-geocoding | A city of your library alone lists the photos taken there, newest first |
| `"maison à Willems"`, `"beach Bray-Dunes"` | GPS + CLIP | The city restricts the search, the rest of the query ranks the photos there |
| Person name (People tab → open) | HDBSCAN clusters + your labels | Per-person photo grid |
| Map marker on the Places tab | GPS aggregation | Clustered markers, click to filter |

CLIP knows what a house looks like, not which house is yours, so a query that names a city your photos were taken in is split: the city becomes a place filter (shown as a **Place** chip above the results) and CLIP ranks the photos there by the rest of the query. Cities match on whole words, ignoring case, accents and hyphens; a preposition just before the city ("à", "in", "near"…) is dropped. Click the chip's × to search the whole library with the full query instead. An explicit place in **Filters** turns the detection off.

### People and dates in the query

Named people and dates are read the same way, in French and English, each shown as a chip you can remove:

| Query | Meaning |
|---|---|
| `anna plage` | "plage" among the photos of Anna |
| `Anna et Léo à Lille` | Photos with both of them, taken in Lille |
| `gâteau août 2021`, `beach last summer` | The words, within these dates |
| `14/07/2019`, `2018-2020`, `il y a 3 ans`, `last month` | Dates alone list the photos, newest first |

- A first name works when only one named person has it; otherwise type the full name or give that person [another name](people.md#other-names), such as "Mamie". First names that are also everyday words (Pierre, Rose, Marine, Grace…) need a capital letter.
- A month or a season is a date only with a year or "dernier" / "last". "Jardin en été" still goes to the search model, which knows what summer looks like. Winter 2021 runs from December 2021 to February 2022.
- "Il y a 3 ans" means that whole calendar year, "last week" the previous Monday to Sunday.

### Text in photos

With `OCR_ENABLED=1` (on both the indexer and the app; off by default), the indexer reads the text written in photos: shop signs, tickets, posters, screenshots. When every word of a search is written on a photo, that photo comes first, and a **Written on the photo** chip says so. Click its × to rank by appearance only.

- Words match whole, ignoring case and accents: "facture" does not find "factures".
- Reading covers about 50 languages in Latin script, plus Chinese and Japanese. The last two are written without spaces, so only a whole line of text matches.
- Thumbnails are 512 px, so small print is lost. On public photos with annotated text, words taller than 1.5 % of the image were found 56 % of the time, smaller ones rarely. Printed receipts filling the frame were read almost perfectly.
- Searching 670 photos for one word written on one of them, SigLIP 2 alone had the photo in its top 5 for 46 % of the words; with text reading, 66 %.
- It takes about 0.2 s per ordinary photo and 0.3 to 0.7 s per photo with text on one Apple Silicon thread; expect more on a small server. Videos are not read.

### Type filter

**Filters → Type** lists the categories Proton computes on upload: selfies, screenshots, portraits, panoramas, bursts, Live Photos, RAW… They arrive with the regular full scan, with nothing to download again. The list only shows categories your library contains.

### Saved searches

**Save search** keeps the text and the filters under a name. Saved searches are private to each user and open from the top of the **Filters** panel. They store the question, not the results: "Anna, last summer" moves with the years.

### Sort order

The **Sort** menu above the results switches between **Best match** (CLIP similarity) and **Newest first** / **Oldest first**. The date orders take the 300 best matches and sort them by date, so they show the relevant photos chronologically instead of the whole library.

### Demo: typing "dog", "beach", "Lille"

<div class="pf-video">
  <video src="../assets/screencasts/search-typing.mp4" controls preload="metadata"></video>
</div>

<p class="pf-shot-caption">Type a word, the grid re-ranks in real time. No submit needed.</p>

### Performance

The CLIP matrix (every photo's 512-d vector) is cached in process memory. It's rebuilt only when the clip row count changes or after the 60-second TTL — even on a 100k-photo library the rebuild is ~88 MB of numpy data, sub-second.

Each search request computes `X @ q` (a single matrix-vector multiply) and returns the top-k uids. Typical latency: a few ms.

## Face search by example

Click **Search by example** in the top bar. A modal opens with a dropzone.

![Face search modal](../assets/screenshots/face-search-upload.png){ loading=lazy }

Drop a photo (or click to choose one) containing a face. The face is detected with RetinaFace, embedded with ArcFace, and the closest matches in your library are returned, ranked by cosine similarity.

![Person detail from a face search](../assets/screenshots/person-detail.png){ loading=lazy }

The uploaded photo is **never stored** and **never sent to Proton**. It is decoded in memory, embedded, then immediately discarded. The request only carries a 512-float32 embedding vector.

## How CLIP + face search differ

| | Free-text | Face search by example |
|---|---|---|
| Query | Text | Image (must contain a face) |
| Embedding model | CLIP ViT-B/32 or SigLIP 2 (`SEARCH_MODEL`) | ArcFace (R50, 512-d) |
| Returns | Top-k similar photos | Top-k similar faces → photos containing them |
| Latency | ~5–20 ms | ~50–200 ms (face detection per request) |

## API endpoints

| Endpoint | Purpose |
|----------|---------|
| `GET /api/search?q=dog&limit=100` | Free-text semantic search |
| `POST /api/search/face` | Face search by example (multipart upload) |

Both require authentication.

## Tips

- **Compound queries work.** Type `"beach paris"` and CLIP blends both concepts.
- **CLIP's zero-shot vocabulary is enormous.** It can match *"renaissance painting"*, *"concert crowd"*, *"labrador"*, *"sunset over the ocean"* without ever having seen those labels in your library.
- **Place names win over text.** When you type `"Paris"`, the GPS path is preferred over CLIP — there are usually more photos with `place='Paris, France'` than photos that CLIP thinks look Parisian.
- **Face search needs a real face.** Group photos where the face is tiny don't work well. Crop or zoom in.

---

**Next:** [People](people.md) dives into clustering, naming, and the per-person map.
