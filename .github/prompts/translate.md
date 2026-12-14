---
mode: 'edit'
description: 'Translate from english to german'
---

Translate all missing or outdated terms from english to german:

- Check the file locale/de/LC_MESSAGES/django.po for updates
- Translate each message, where the english term was updated or the translation is missing
- Remove obsolete (`#~`) and fuzzy (`#, fuzzy`) entries; never leave lazy/guessed translations behind
- Refresh the catalogue with `python manage.py makemessages --all --no-location --no-obsolete` and verify with `scripts/check_translations.py`
- Try to avoid direct speech, if not possible use the informal german version ("du")
