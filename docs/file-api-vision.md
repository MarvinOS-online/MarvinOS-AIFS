# File API Vision routes

MarvinOS Vision lists clustered people and objects already stored by the vision
indexer. It does not detect faces or objects again. Desktop apps call these
routes on the Unix socket. The Web Console proxies `/api/file-api/vision/...`.

Auth is the same local token plus desktop identity as Search. You only see
clusters from files the calling user can already open.

## List clusters

`GET /vision/clusters?kind=person|object&named=unknown|named|all&limit=80&offset=0`

Named clusters come first. The remaining clusters follow in visual-similarity order, so nearby cards look alike.

```json
{
  "kind": "person",
  "named": "unknown",
  "total": 12,
  "clusters": [
    {
      "entity_id": "person_abc",
      "kind": "person",
      "name": "",
      "named": false,
      "label": "unidentified person",
      "count": 4,
      "detection_id": 91,
      "file_id": 1204,
      "path": "/home/you/Pictures/a.jpg",
      "filename": "a.jpg",
      "quality": 0.91,
      "thumbs": [
        {"detection_id": 91, "file_id": 1204, "path": "/home/you/Pictures/a.jpg", "filename": "a.jpg"}
      ]
    }
  ]
}
```

`GET /vision/clusters/{entity_id}` returns the same cluster plus each detection
(`detection_id`, `file_id`, `path`, `filename`, `quality`). List cards still
show a few preview crops. Clicking a crop opens a review of every photo for
that ID, where mismatches can be checked off. Right-click a crop to open that
identity, the original photo, or that photo’s source folder.

## Photo review

The Vision apps open `GET /vision/clusters/{entity_id}` and show every crop.
Right-click a crop to open that identity, the original photo, or that photo’s
source folder.
Checked mismatches are
removed with:

`POST /vision/clusters/{entity_id}/split`

```json
{"detection_ids": [91, 104]}
```

Each checked detection leaves that cluster. A later vision pass on the same
photo keeps the mismatch off the rejected ID.

## Delete a group

`POST /vision/clusters/{entity_id}/trash`

Moves every photo for that ID to the calling user's Trash, then drops those
files from the index. A photo that also shows other people or objects is moved
with the rest of the group.

```json
{
  "entity_id": "person_abc",
  "trashed": 12,
  "paths": ["/home/you/Pictures/a.jpg"],
  "failed": []
}
```

## Photo folders

`POST /vision/clusters/{entity_id}/folder` or `POST /vision/folder`

```json
{"entity_id": "person_abc", "open": true}
```

These routes still write a `/tmp/marvinos-vision-*` directory of symlinks.
The Vision apps use the photo review instead, so mismatches can be checked.
Pass `"open": false` when the caller will open the folder itself. For an
overlap, send `entity_ids` with every ID in the group; the folder then
contains photos that have all of those IDs.

```json
{
  "dir": "/tmp/marvinos-vision-ab12cd",
  "linked": 17,
  "skipped": 0
}
```

## Overlaps

`GET /vision/overlaps?named=unknown|named|all`

An overlap is the set of person and object IDs that appear together in the same
photo. Photos with the same set share one overlap card.

## Crops

`GET /vision/crops/{detection_id}` returns a JPEG cropped from the stored
bounding box.

## Names

`POST /vision/clusters/{entity_id}/name`

```json
{"name": "Ada"}
```

The name is stored on that cluster, written into each matching photo’s tags and
fact card, and queued for RAG. One cluster has one name line. Several names
for the same person go on that line, separated by commas, for example
`Ada Lovelace, Ada`. Click Save to store the line. Saving again replaces the
previous line.
`DELETE /vision/clusters/{entity_id}/name` clears it. Re-running vision keeps
the stored name.

MarvinOS Vision and the Web Console open the People list on All, so named
groups stay visible with their photos and identity name. The name box on that
card can be edited later. Unknown and Named still filter the same list.

## Same identity

`POST /vision/merge`

```json
{"entity_ids": ["person_abc", "person_def"]}
```

Marks two or more person IDs as one person. The surviving ID is the cluster
with the most photos. Names move onto that ID. Later vision matches of a
merged ID keep using the surviving ID. `GET /vision/clusters` then lists
those photos as one group. After Same identity, MarvinOS Vision and the Web
Console reload that list.
