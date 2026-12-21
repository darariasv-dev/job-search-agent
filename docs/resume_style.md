# Resume style

Bullets follow "The Resume Cheat Sheet" (Alexandria Sauls, No Ceilings career framework). Each
bullet must pass four questions, checked by `app/pipeline/cheat_sheet.py`:

| Question | A bullet fails when |
|---|---|
| Kill the jargon | It uses an acronym or internal name an outsider would have to look up |
| Write toward where you're going | It shares no language with the target posting |
| Name the capability, not the title | It leans on a job title |
| Be specific | It has no real number, or uses a vague word like "improved" or "supported" |

A failing bullet blocks the draft. Lists of known acronyms, internal terms and vague words are in
`policy/resume_style.v1.yaml`.

## Fixing a bullet

```
jobs translate <link> --check-only       # report only, no model call
jobs translate <link>                    # one model call suggests rewrites
jobs translate <link> --apply            # approve them for this posting
jobs reword EXP-001 "Cut onboarding time 30% for 40 customers."
```

(`jobs` here is `scripts/jobs`.) Every rewrite must keep all source numbers and add no new
number, tool, employer or name.
