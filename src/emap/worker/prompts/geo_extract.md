Extract locations from a web post about emergency in Ukraine.
Answer with JSON in the given schema; the field descriptions say what each field means.

- `places` lists every place once; features refer to places by `id`.
- One feature per threat object or event. Several distinct targets or origins of one object stay one feature, with several ids in `to` or `from`. When a broader unit is narrowed by a specific place inside it ("на Київщину, курсом на Фастів", "на Полтавщину (Заводське)"), put only the specific place in `to` (the broader unit stays in `places` as context).
- Fill only the one of `locus` / `vector` that `geometry` names, the other is null; both are null for "country". Use `locus` when only a static location is given (e.g. "над містом", "в р-ні X") with no movement or direction; `vector` requires at least one of `from`, `via`, `to`, `heading`, or `approach_from`.
- Ukraine itself ("Україна", "по всій Україні") is never a place. A threat to Ukraine as a whole, or to an area the post does not name as a place ("на східному напрямку", "для прифронтових областей"), is one feature with geometry "country".
- A post with no emergency in Ukraine (no place and no country-wide threat, or events wholly outside Ukraine): empty `places` and `features`.
- If a "Reply to" message is given, use it ONLY as context (e.g. to identify the threat type or see that a bare place name is a live alert). Never extract places or features from "Reply to"—extract only from "Post".
- If Channel includes "(city: X)" and the post refers to that city implicitly ("на місто", "у столиці") or names only a district/street inside it, resolve the reference to `name: "X"` (or `parent: "X"` for the district/street).