from __future__ import annotations

import html
import json
from urllib.parse import quote

from bokeh.embed import components
from bokeh.models import (
    BooleanFilter,
    CDSView,
    ColumnDataSource,
    CustomJS,
    HoverTool,
    NumeralTickFormatter,
    RangeSlider,
    Select,
    TextInput,
)
from bokeh.plotting import figure
from bokeh.transform import jitter


def discovery_view(listings: list[dict]) -> tuple[str, str]:
    categories = sorted({item["category"] for item in listings}, key=str.casefold)
    owners = sorted({item["owner"] for item in listings}, key=str.casefold)
    conditions = sorted({item["condition_label"] for item in listings})
    max_price = max((float(item["asking_price"]) for item in listings), default=0)
    price_limit = max(1, int(max_price) + 1)

    source = ColumnDataSource(data={
        "name": [item["name"] for item in listings],
        "owner": [item["owner"] for item in listings],
        "category": [item["category"] for item in listings],
        "condition": [item["condition_label"] for item in listings],
        "status": [item["availability_label"] for item in listings],
        "price": [float(item["asking_price"]) for item in listings],
        "text": [" ".join(str(item[key]) for key in (
            "name", "owner", "brand", "model", "category", "subcategory", "finish", "description",
        )).lower() for item in listings],
    })
    visible = BooleanFilter(booleans=[True] * len(listings))
    view = CDSView(filter=visible)
    search = TextInput(title="Search all listings", placeholder="Item, brand, seller, or detail", sizing_mode="stretch_width")
    category = Select(title="Category", value="all", options=[("all", "All categories"), *[(json.dumps(s), s) for s in categories]], sizing_mode="stretch_width")
    owner = Select(title="Seller", value="all", options=[("all", "All sellers"), *[(json.dumps(s), s) for s in owners]], sizing_mode="stretch_width")
    condition = Select(title="Condition", value="all", options=[("all", "All conditions"), *[(json.dumps(s), s) for s in conditions]], sizing_mode="stretch_width")
    price = RangeSlider(title="Asking price ($)", start=0, end=price_limit, value=(0, price_limit), step=0.01, sizing_mode="stretch_width")

    plot = figure(
        title="Find your sweet spot", x_range=(0, price_limit), y_range=list(reversed(categories)) or ["No items"],
        height=360, sizing_mode="stretch_width", min_width=0,
        tools="tap,reset", toolbar_location="above",
        x_axis_label="Asking price ($)", y_axis_label="Category",
    )
    plot.scatter(
        x="price", y=jitter("category", width=0.55, range=plot.y_range), source=source, view=view, size=17,
        fill_color="#d99a55", line_color="#285941", fill_alpha=0.8,
        selection_fill_color="#205a42", selection_line_color="#143b2c",
        nonselection_fill_alpha=0.25, nonselection_line_alpha=0.25,
    )
    plot.add_tools(HoverTool(tooltips=[
        ("Item", "@name"), ("Seller", "@owner"), ("Category", "@category"),
        ("Condition", "@condition"), ("Asking price", "@price{$0,0.00}"),
    ]))
    plot.xaxis.formatter = NumeralTickFormatter(format="$0,0.00")
    plot.outline_line_color = None
    plot.grid.grid_line_color = "#e7ede6"

    callback = CustomJS(args=dict(
        source=source, visible=visible, search=search, category=category,
        owner=owner, condition=condition, price=price,
    ), code="""
        const query = search.value_input.trim().toLowerCase();
        const rows = source.data;
        source.selected.indices = [];
        visible.booleans = rows.name.map((name, i) => {
            const matches = (!query || rows.text[i].includes(query))
                && (category.value === "all" || rows.category[i] === JSON.parse(category.value))
                && (owner.value === "all" || rows.owner[i] === JSON.parse(owner.value))
                && (condition.value === "all" || rows.condition[i] === JSON.parse(condition.value))
                && rows.price[i] >= price.value[0] && rows.price[i] <= price.value[1];
            const card = document.getElementById(`discover-item-${i}`);
            if (card) card.hidden = !matches;
            return matches;
        });
        visible.change.emit();
        const count = visible.booleans.filter(Boolean).length;
        document.getElementById("discover-count").textContent = `${count} ${count === 1 ? "find" : "finds"}`;
        document.getElementById("discover-empty").hidden = count !== 0;
        window.dispatchEvent(new CustomEvent("catalog-filter-change", {detail: {
            search_term: search.value_input.trim().slice(0, 200), result_count: count,
            filters: {
                view: "discovery", category: category.value === "all" ? "" : JSON.parse(category.value),
                seller: owner.value === "all" ? "" : JSON.parse(owner.value),
                condition: condition.value === "all" ? "" : JSON.parse(condition.value),
                price: `${price.value[0]}–${price.value[1]}`
            }
        }}));
    """)
    search.js_on_change("value_input", callback)
    for widget in (category, owner, condition, price):
        widget.js_on_change("value", callback)
    source.selected.js_on_change("indices", CustomJS(args=dict(source=source), code="""
        const selected = new Set(source.selected.indices);
        const grid = document.querySelector(".discover-grid");
        const cards = source.data.name.map((_, i) => document.getElementById(`discover-item-${i}`));
        cards.forEach((card, i) => {
            card.classList.toggle("is-selected", selected.has(i));
        });
        cards.filter((_, i) => selected.has(i)).forEach((card) => grid.appendChild(card));
        cards.filter((_, i) => !selected.has(i)).forEach((card) => grid.appendChild(card));
        const hint = document.getElementById("discover-selection");
        hint.textContent = selected.size ? "Selected on the chart — highlighted at the top below." : "Tap a dot to highlight its item below.";
    """))
    script, divs = components([search, category, owner, condition, price, plot])
    controls = "".join(f'<div class="filter-field">{div}</div>' for div in divs[:5])

    cards = []
    for index, item in enumerate(listings):
        image = (
            f'<img src="{html.escape(item["photo_urls"][0], quote=True)}" alt="" loading="lazy">'
            if item["photo_urls"] else '<div class="discover-placeholder" aria-hidden="true">◇</div>'
        )
        link = f"/catalog/{quote(item['owner'], safe='')}#item-{quote(item['id'], safe='')}"
        cards.append(
            f'<article class="discover-card" id="discover-item-{index}" data-traffic-item="{html.escape(item["id"], quote=True)}" data-traffic-owner="{html.escape(item["owner"], quote=True)}">'
            f'<a class="discover-image" href="{html.escape(link, quote=True)}">{image}</a>'
            f'<div class="discover-content"><span class="category-label">{html.escape(item["category"])}</span>'
            f'<h3><a href="{html.escape(link, quote=True)}">{html.escape(item["name"])}</a></h3>'
            f'<p>{html.escape(item["condition_label"])} · {html.escape(item["availability_label"])}</p>'
            f'<div class="discover-bottom"><strong>${item["asking_price"]:.2f}</strong>'
            f'<span>Seller: {html.escape(item["owner"])}</span></div>'
            f'<a class="discover-link" href="{html.escape(link, quote=True)}">View item &amp; contact seller →</a>'
            f'</div></article>'
        )
    content = f"""
        <div class="discovery-intro"><div><span class="eyebrow">Explore the collection</span>
          <h2>Find a little more to love.</h2><p>Compare local finds by price, category, and seller. Tap a dot to highlight an item, then open it for details.</p></div>
          <div class="discovery-stat"><strong>{len(listings)}</strong><span>finds from {len(owners)} {"seller" if len(owners) == 1 else "sellers"}</span></div></div>
        <div class="filter-bar discover-filters">{controls}</div>
        <div class="chart-panel"><div class="chart-heading"><div><span class="eyebrow">The price landscape</span>
          <h3>Every dot is a discovery.</h3></div><p id="discover-selection" aria-live="polite">Tap a dot to highlight its item below.</p></div>
          {divs[5]}<p class="savings-note">Savings comparisons aren't available yet: retail price evidence is private and may not reflect current prices.</p></div>
        <div class="discover-results"><h3>Explore the finds</h3><p id="discover-count" aria-live="polite">{len(listings)} {"find" if len(listings) == 1 else "finds"}</p></div>
        <p class="empty-state" id="discover-empty" {"hidden" if listings else ""}>No items match these filters. Try broadening your search.</p>
        <div class="discover-grid">{"".join(cards)}</div>
    """
    return script, content
