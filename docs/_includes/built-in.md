{%- comment -%}
What the pages say of every built-in plugin, by `order`. Each one's text is in its own file in `docs/_parts/`, so two branches that add or edit a plugin do not conflict. `field` is `builtin`, `page` or `about`, each a list of names, or a part's text: `when_off`, `fix` or `check`.
{%- endcomment -%}
{%- assign field = include.field -%}
{%- assign parts = site.parts | where_exp: "part", "part.builtin" | where_exp: "part", "part[field]" | sort: "order" -%}
{%- for part in parts -%}
{%- if field == "builtin" -%}
{%- if forloop.last -%}{{ "and " }}{%- endif -%}
{{ part.title }}, at `plugins/{{ part.builtin }}/`,{%- unless forloop.last -%}{{ " " }}{%- endunless -%}
{%- elsif field == "page" -%}
{%- if forloop.last -%}{{ " or " }}{%- elsif forloop.first == false -%}{{ ", " }}{%- endif -%}{{ part.page }}
{%- elsif field == "about" -%}
{%- if forloop.last -%}{{ " and " }}{%- elsif forloop.first == false -%}{{ ", " }}{%- endif -%}{{ part.title }}
{%- else -%}
{%- if field == "check" -%}{{ "; " }}{%- elsif forloop.first == false -%}{%- if field == "fix" -%}{{ ", and " }}{%- else -%}{{ " " }}{%- endif -%}{%- endif -%}{{ part[field] }}
{%- endif -%}
{%- endfor -%}
{%- if field == "about" -%}
{{ " have no page." }}{%- for part in parts -%}{{ " " }}{{ part.about }}{%- endfor -%}
{%- endif -%}
