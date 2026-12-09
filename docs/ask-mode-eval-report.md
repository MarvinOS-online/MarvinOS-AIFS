# Ask Mode Evaluation Report (Round 2)

**Run window:** 2026-09-16T18:32:21.620362+00:00 → 2026-09-16T18:38:01.364346+00:00
**API:** `https://127.0.0.1/file-api/ask`
**Modes:** `filesystem`, `rag`, `both`
**Controls:** `search_again=true`, empty history/reuse, `limit=12`

Re-run after context fixes: 24k cap, no CSV chunk dumps, identity stubs, newer-wins fact reconcile, context-builder allow DB paths outside narrowed SCAN_ROOTS.

Artifacts: [`ask-mode-eval-raw.json`](ask-mode-eval-raw.json), [`ask-mode-eval-metrics.json`](ask-mode-eval-metrics.json), [`ask-mode-eval-scores.json`](ask-mode-eval-scores.json).

## Before vs after (context)

| Mode | R1 rubric | R2 rubric | R1 avg ctx | R2 avg ctx | R1 avg lat | R2 avg lat |
|---|---:|---:|---:|---:|---:|---:|
| filesystem | 46 | **50** | 101,877 | **8,667** | 17.9s | **12.8s** |
| rag | 9 | **15** | 74,775 | **1,165** | 17.7s | **7.0s** |
| both | 60 | **67** | 136,875 | **4,520** | 26.1s | **14.2s** |

**Max context this run:** filesystem 15,478, rag 6,966, both 15,330 (all ≤24k).

## Aggregate rubric (Round 2)

| Dimension (/20) | filesystem | rag | both |
|---|---:|---:|---:|
| relevance | 9 | 0 | 12 |
| coverage | 10 | 0 | 14 |
| faithfulness | 13 | 15 | 16 |
| specificity | 9 | 0 | 12 |
| mode_fitness | 9 | 0 | 13 |

**Headline:** Context bloat is fixed. Rubric: **both 67**, **filesystem 50**, **rag 15** (was 60 / 46 / 9). Faithfulness rose mainly because answers no longer drown in CSV dumps; RAG alone is still weak on photo/intent routing.

## Per-question (Round 2)

### Q1. Photos of people

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 10 | 28.8s | 22 | 14,370 | Based on the provided details from the user's request, here is a concise and factual description of each image:  ### Image: People from Prin |
| rag | 2 | 6.1s | 1 | 446 | You could not find relevant files. |
| both | 10 | 29.5s | 24 | 15,330 | Here are concise descriptions of the provided images:  ### Image: People from Princeton University (People)__Pic#031 Nov 24, 2003 Mon @ 02.0 |

- **filesystem:** People photos gallery; concise image descriptions.
- **rag:** No relevant files (honest empty).
- **both:** Same gallery strength as filesystem.

### Q2. Which photos were taken in Philadelphia or Pennypack Park?

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 6 | 15.2s | 24 | 14,848 | Based on the provided image details and metadata, here is a concise factual description of the scene:  **Image Description:** The image show |
| rag | 2 | 10.0s | 1 | 709 | The provided source context does not contain any information about photos taken in Philadelphia or Pennypack Park. Therefore, I could not fi |
| both | 10 | 19.2s | 13 | 7,831 | The photos taken in Philadelphia or Pennypack Park were captured in:  1. **Philadelphia ,Pennypack Park__DSCF0092 4.JPG**    - Summary: A bl |

- **filesystem:** Selected Pennypack photos but answer drifted to single-scene description.
- **rag:** Honest no photos in context.
- **both:** Lists Pennypack/Philadelphia photos correctly.

### Q3. Who appears most often across my indexed photos?

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 2 | 11.2s | 3 | 1,994 | Based on the provided sources, there is no clear indication of who appears most often across indexed photos. The sources are related to list |
| rag | 0 | 7.1s | 1 | 504 | Based on the provided source context from the file `new-RE-2.csv`, Adrienne Mickels appears most often across the indexed photos. This concl |
| both | 2 | 13.2s | 1 | 618 | I could not find relevant files. |

- **filesystem:** Still wrong sources (lists); honest that it cannot tell who appears most.
- **rag:** Hallucinated person from CRM CSV as photo frequency.
- **both:** No relevant files; still no visual-entity path.

### Q4. Summarize what is in Atlantic City__DSCF0011 2.JPG

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 10 | 4.5s | 1 | 388 | The image file "Atlantic City__DSCF0011 2.JPG" is a photograph of a gray metal street lamp pole. The lamp has a curved horizontal arm that s |
| rag | 2 | 6.1s | 1 | 640 | I could not find relevant files. |
| both | 3 | 13.4s | 3 | 1,452 | The provided sources do not contain any information related to Atlantic City__DSCF0011 2.JPG. Therefore, I could not find relevant files for |

- **filesystem:** Exact file; lamp-pole summary.
- **rag:** Honest miss.
- **both:** Selected Atlantic City files but answer claimed no info — over-refuse.

### Q5. Find outdoor photos with trees or parks

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 2 | 0.6s | 0 | 0 | Based on the provided source context, there is no information available to find outdoor photos with trees or parks. |
| rag | 2 | 11.9s | 13 | 6,966 | There are no outdoor photos with trees or parks in the provided sources. The files do not contain any images, and their contents are related |
| both | 2 | 9.5s | 3 | 1,319 | I could not find relevant files to answer the question about outdoor photos with trees or parks. |

- **filesystem:** Zero hits; FTS still misses outdoor/park tags.
- **rag:** Non-image sources; correctly says no outdoor photos.
- **both:** No relevant files.

### Q6. What CSV files relate to LPL Financial?

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 5 | 11.6s | 24 | 14,636 | The provided list does not contain any file named "commissions_report.csv". Therefore, there is no relevant information about commissions or |
| rag | 2 | 2.1s | 0 | 0 | Based on the provided source context, there are no CSV files related to LPL Financial available. |
| both | 10 | 10.3s | 7 | 3,944 | The CSV file that relates to LPL Financial is **20170413_LPL_Financial_parse.csv**. This file contains contact information for advisors, but |

- **filesystem:** Includes LPL CSV among 24 but answer talks about commissions_report.
- **rag:** Empty; honest.
- **both:** Names 20170413_LPL_Financial_parse.csv correctly.

### Q7. List realtor.com match list files and what they contain

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 0 | 27.5s | 24 | 15,478 | Based on the provided information, it appears that you have a collection of Python scripts and XML files with various attributes and referen |
| rag | 1 | 7.7s | 1 | 462 | The provided source file `/host/home/code/Programming Projects - legacy/BI/Unssed/new-mailch.csv` contains information about a single match  |
| both | 10 | 14.7s | 5 | 3,224 | The provided files contain match list files from realtor.com, each with a summary and some details about matched entries. Here's what they c |

- **filesystem:** Scripts/XML noise; answer not about realtor lists.
- **rag:** Wrong CSV (mailch).
- **both:** Lists realtor.com match files and contents.

### Q8. When was Philadelphia Mummers__DSCF0055 2.JPG taken, and what does it show?

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 5 | 10.8s | 24 | 13,238 | Here is the summarized summary for each image:  ### Philadelphia Mummers__DSCF0058 2.JPG  **Summary:** A group of people in vibrant, colorfu |
| rag | 2 | 6.5s | 1 | 665 | The provided source files do not contain any information about the photograph "Philadelphia Mummers__DSCF0055 2.JPG" or when it was taken. T |
| both | 9 | 10.2s | 8 | 4,762 | Philadelphia Mummers__DSCF0055 2.JPG was taken on 2026-09-15T15:40:31+00:00. The image shows a street scene with people in colorful costumes |

- **filesystem:** Target among many; summarizes other Mummers frames, weak on asked file date.
- **rag:** Honest miss.
- **both:** Answers target file; date looks like indexed_at not capture EXIF.

### Q9. Are there duplicate copies of the same photo under different names?

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 1 | 8.3s | 12 | 8,266 | Based on the provided sources, there are no duplicate copies of the same photo under different names. Each source file has a unique filename |
| rag | 1 | 6.3s | 1 | 640 | The provided source file, `/host/home/code/Programming Projects - legacy/BI2/matched-realtor-3.csv`, does not contain any information relate |
| both | 5 | 9.6s | 4 | 1,859 | There are no duplicate copies of the same photo under different names in the provided sources. The two files mentioned, "UnderEnergyImage.pn |

- **filesystem:** Claims no duplicates without SHA check.
- **rag:** CRM CSV irrelevant.
- **both:** Mentions UnderEnergyImage.png pair but says no duplicates.

### Q10. What documents mention California matched lists?

| Mode | Score | Latency | Selected | Context | Answer excerpt |
|---|---:|---:|---:|---:|---|
| filesystem | 9 | 9.2s | 6 | 3,449 | The document `matched-CALastRun.csv` mentions California matched lists. This file contains a list of customer IDs and their corresponding ad |
| rag | 1 | 6.2s | 1 | 614 | There are no documents in the provided sources that mention "California matched lists." The source file `new-CA.csv` is a CSV file without a |
| both | 6 | 12.4s | 8 | 4,857 | None of the provided documents explicitly mention "California matched lists." The files seem to contain various customer and company data, b |

- **filesystem:** Finds matched-CALastRun.csv.
- **rag:** new-CA.csv but denies CA matched lists.
- **both:** Has matched-CA* sources but answer over-refuses.

## What improved

- Context sizes collapsed (~100k–400k → typically under 16k, hard-capped at 24k).
- Answers more often address the question instead of dumping CRM rows / YAML chunks (Q2 both, Q6 both, Q7 both, Q8 both).
- Avg latency dropped (~26s → ~14s for both).

## What remains

- RAG alone still fails photo questions (empty or wrong docs).
- No visual-entity Ask path (Q3).
- Outdoor/tag FTS still empty (Q5).
- Duplicate SHA groups still not consulted (Q9).
- Occasional over-refuse when sources are present (Q4 both, Q10 both).
- Exact-filename asks still expand to large galleries on filesystem (Q8).

