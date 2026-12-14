"""Reusable Django admin list filters."""

from django import forms
from django.contrib import admin
from django.contrib.admin.widgets import AutocompleteSelect


class AutocompleteListFilter(admin.FieldListFilter):
    """Sidebar filter for a foreign key, using the admin's autocomplete widget.

    Unlike ``RelatedFieldListFilter`` it doesn't list every related object up
    front: the options are fetched as you type from the admin autocomplete
    endpoint, so it stays fast with many items or users. The related model's
    admin must define ``search_fields``.

    The model admin using it must include :attr:`media` (see
    :func:`autocomplete_filter_media`), which loads select2.
    """

    template = "admin/autocomplete_list_filter.html"

    def __init__(self, field, request, params, model, model_admin, field_path):  # noqa: PLR0913, PLR0917
        self.lookup_kwarg = f"{field_path}__{field.target_field.name}__exact"
        self.lookup_kwarg_isnull = f"{field_path}__isnull"
        value = params.get(self.lookup_kwarg)
        # Django passes query parameters as lists.
        self.lookup_val = value[-1] if isinstance(value, list) else value
        super().__init__(field, request, params, model, model_admin, field_path)

        remote_model = field.remote_field.model
        form_field = forms.ModelChoiceField(
            queryset=remote_model._default_manager.all(),  # noqa: SLF001
            required=False,
            widget=AutocompleteSelect(
                field,
                model_admin.admin_site,
                attrs={
                    "data-autocomplete-filter": self.lookup_kwarg,
                    "style": "width: 100%",
                },
            ),
        )
        self.rendered_widget = form_field.widget.render(
            name=self.lookup_kwarg,
            value=self.lookup_val or None,
        )
        self.title = field.verbose_name

    def has_output(self):
        return True

    def expected_parameters(self):
        return [self.lookup_kwarg, self.lookup_kwarg_isnull]

    def choices(self, changelist):
        # Rendered by the template from ``rendered_widget``; the reset link
        # clears this filter.
        yield {
            "selected": self.lookup_val is None,
            "query_string": changelist.get_query_string(
                remove=[self.lookup_kwarg, self.lookup_kwarg_isnull]
            ),
            "display": "",
        }


def autocomplete_filter_media(model_admin, field):
    """Media (select2 + autocomplete) needed by :class:`AutocompleteListFilter`."""
    return AutocompleteSelect(field, model_admin.admin_site).media
