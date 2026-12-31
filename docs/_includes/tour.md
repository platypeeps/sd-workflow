{%- comment -%}
The sidebar entries of one group, by name. Each one's text is `tour` in its own file in `docs/_parts/`, so two branches that add or edit an entry do not conflict.
{%- endcomment -%}
{%- capture line %}
{% endcapture -%}
{%- assign rows = site.parts | where: "group", include.group | sort: "page" -%}
{%- for part in rows -%}
{%- unless forloop.first -%}{{ line }}{%- endunless -%}
{{ include.indent }}- **{{ part.page }}**: {{ part.tour }}
{%- endfor -%}
