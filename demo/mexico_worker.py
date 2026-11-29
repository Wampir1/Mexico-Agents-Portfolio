"""Run the real job worker with synthetic publisher and model boundaries."""

from datetime import timedelta
from unittest.mock import patch

from backend import sources, worker
from backend.generation import GenerationCancelled
from backend.selection import validate_selection
from tests.source_fixtures import OfflineFetcher, config, html_article, item, rss

TITLE = "Un parque industrial de demostración amplía su capacidad"
SPANISH = (
    "<h1>Un parque industrial de demostración amplía su capacidad</h1>"
    "<h2>Introducción</h2><p>Puerto Claro, una ciudad ficticia, inauguró una nave de "
    "almacenamiento en su parque industrial. El recinto aumenta la capacidad disponible "
    "y facilita que los proveedores locales agrupen pedidos antes de enviarlos.</p>"
    "<h2>La capacidad adicional</h2><p>La nave concentra servicios de almacenamiento "
    "y clasificación. El supuesto proyecto incluyó talleres para enseñar a equipos pequeños "
    "a preparar mercancía de distintas empresas en un espacio compartido.</p>"
    "<p><em>En el escenario de prueba, un análisis de DemoDesk señala que la utilidad del "
    "espacio dependería de qué tan fácil sea reservarlo durante periodos de alta demanda.</em></p>"
    "<h2>Conclusión</h2><p>La apertura ilustra cómo una inversión logística podría reducir "
    "la coordinación entre proveedores. Esta publicación usa datos de demostración.</p>"
)
ENGLISH = (
    "<h1>A demonstration industrial park expands capacity</h1>"
    "<h2>Introduction</h2><p>Puerto Claro, a fictional city, opened a warehouse at its "
    "industrial park. The facility increases capacity and makes it easier for local "
    "suppliers to consolidate orders for shipment.</p>"
    "<h2>Additional capacity</h2><p>The warehouse combines storage and sorting services. "
    "The fictional project included workshops on preparing goods from several businesses "
    "in one shared space.</p>"
    "<p><em>In the test scenario, DemoDesk notes that the facility’s value would depend "
    "on how easy it is to book during periods of peak demand.</em></p>"
    "<h2>Conclusion</h2><p>The opening illustrates how a logistics investment could reduce "
    "coordination overhead for suppliers. This publication uses demonstration data.</p>"
)


async def demo_sources(started_at, _live_config):
    demo_config = config(count=15)
    feed = demo_config["feeds"][0]
    feed["publisher"] = "Demo Economics"
    published = (started_at - timedelta(hours=1)).isoformat()
    entry = item(date=published, title=TITLE)
    routes = {feed["url"]: rss([]) for feed in demo_config["feeds"]}
    routes[feed["url"]] = rss([entry])
    source = (
        "El parque industrial de Puerto Claro, una localidad ficticia creada para esta "
        "demostración, inauguró una nueva nave de almacenamiento. Los proveedores locales "
        "pueden reunir pedidos antes de enviarlos a sus destinos. La instalación ofrece "
        "servicios compartidos de almacenamiento, clasificación y preparación de mercancía. "
        "El supuesto proyecto incluyó talleres para enseñar a equipos pequeños a preparar "
        "productos de distintas empresas dentro de un mismo recinto. La administración local "
        "evaluará el uso del espacio en temporadas de mayor demanda antes de decidir si "
        "extiende el servicio. Todos los detalles del caso son ficticios."
    )
    routes[entry["link"]] = html_article(title=TITLE, date=published, text=source)
    return await sources.collect_sources(started_at, demo_config, fetcher=OfflineFetcher(routes))


def demo_selection(articles):
    cards = [{
        "source_id": article["id"],
        "event_key": "synthetic-industrial-park",
        "title": "Учебный пример: расширение индустриального парка",
        "bullets": [
            "Вымышленный город Порт-Кларо открыл новый склад.",
            "Местные поставщики могут объединять заказы перед отправкой.",
        ],
        "significance": "Пример показывает, как общая инфраструктура упрощает логистику.",
    } for article in articles]
    return validate_selection({
        "cards": cards,
        "skipped": [],
        "explanation": "" if cards else "Учебный источник не прошел проверку.",
    }, articles)


def demo_generation(_source, still_active=None):
    if still_active is not None and not still_active():
        raise GenerationCancelled()
    return {"sp": SPANISH, "en": ENGLISH, "metadata": {"provider": "synthetic fixture"}}


def main():
    with (
        patch.object(worker, "collect_sources", demo_sources),
        patch.object(worker, "select_cards", demo_selection),
        patch.object(worker, "generate_articles", demo_generation),
    ):
        worker.main()


if __name__ == "__main__":
    main()
