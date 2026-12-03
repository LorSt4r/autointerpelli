"""Test unitari per parser dei collector (Argo RSS, Spaggiari, UST Torino/Trapani) e sanitizzazione MIM."""

from autointerpelli.collectors.argo_albo import parse_argo_rss
from autointerpelli.collectors.base import domain_fallback_urls, edu_fallback_url, sanitize_school_url
from autointerpelli.collectors.spaggiari_albo import parse_spaggiari_html
from autointerpelli.collectors.ust_torino import parse_ust_torino_html, parse_ust_torino_servizi_html
from autointerpelli.collectors.ust_trapani import parse_ust_trapani_posts
from autointerpelli.config import AppConfig, ZoneConfig
from autointerpelli.discovery import _detect_signals_in_html, parse_mim_csv
from autointerpelli.matching import classify_ust_zone, extract_matching_classes, is_interpello_candidate
from autointerpelli.models import School


def _sample_school() -> School:
    return School(
        code="TOIC84100N",
        name="I.C. RIVALTA",
        provincia="TORINO",
        comune="TORINO",
        zone_key="torino_city",
    )


def test_url_sanitization_and_edu_fallback():
    assert sanitize_school_url("https//www.alighierikennedy.it/dewey/index.php") == "https://www.alighierikennedy.it/dewey/index.php"
    assert sanitize_school_url("www.scuolabaricco.edu.it") == "https://www.scuolabaricco.edu.it"
    assert sanitize_school_url("Non Disponibile") == ""
    assert edu_fallback_url("https://www.marionuccio.gov.it") == "https://www.marionuccio.edu.it"
    assert edu_fallback_url("https://www.scuola.edu.it") is None


def test_parse_mim_csv_filtering():
    csv_data = (
        "ANNOSCOLASTICO,CODICEISTITUTORIFERIMENTO,CODICESCUOLA,DENOMINAZIONEISTITUTORIFERIMENTO,DESCRIZIONECOMUNE,PROVINCIA,DESCRIZIONETIPOLOGIAGRADOISTRUZIONESCUOLA,SITOWEBSCUOLA\n"
        "202627,TOIC8BW00G,TOMM8BW01L,I.C. ALIGHIERI,TORINO,TORINO,ISTITUTO COMPRENSIVO,https//www.alighierikennedy.it/plesso\n"
        "202627,TOIC8BW00G,TOIC8BW00G,I.C. ALIGHIERI,TORINO,TORINO,ISTITUTO COMPRENSIVO,https//www.alighierikennedy.it\n"
        "202627,TOIC84100N,TOIC84100N,I.C. RIVALTA,RIVALTA DI TORINO,TORINO,ISTITUTO COMPRENSIVO,www.icrivalta.edu.it\n"
        "202627,TPIC81700P,TPIC81700P,I.C. M.NUCCIO,MARSALA,TRAPANI,SCUOLA PRIMARIA,www.marionuccio.gov.it\n"
        "202627,TOAA800001,TOAA800001,INFANZIA TEST,TORINO,TORINO,SCUOLA INFANZIA,www.test.edu.it\n"
    )
    cfg = AppConfig(
        zones={
            "torino_city": ZoneConfig(enabled=True, label="Torino", provincia="TORINO", comune="TORINO"),
            "trapani_prov": ZoneConfig(enabled=True, label="Trapani", provincia="TRAPANI", comune=None),
        },
        mim_dataset_url="https://example.org/test.csv",
        mim_catalog_url="https://example.org/cat",
    )
    schools = parse_mim_csv(csv_data, cfg)
    by_code = {s.code: s for s in schools}
    assert set(by_code.keys()) == {"TOIC8BW00G", "TPIC81700P"}
    assert by_code["TOIC8BW00G"].website_url == "https://www.alighierikennedy.it"


def test_detect_argo_sg_sr_codes():
    sig_sg = _detect_signals_in_html(
        '<a href="https://trasparenza-pa.net/?codcli=SG27625">Amministrazione Trasparente</a>',
        "https://www.iscalvinoamico.edu.it/",
    )
    assert sig_sg["argo_cod_cli"] == "SG27625"

    sig_sr = _detect_signals_in_html(
        '<a href="https://SR28362.scuolanext.info">Registro</a>',
        "https://www.omnicomprensivopantelleria.edu.it/",
    )
    assert sig_sr["argo_cod_cli"] == "SR28362"


def test_parse_argo_rss():
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Avviso di interpello scuola primaria ADEE</title>
        <link>https://www.portaleargo.it/albopretorio/online/#/dettaglio-atto?customerCode=SC15310&amp;id=4815000</link>
        <pubDate>Tue, 01 Dec 2026 09:00:00 +0100</pubDate>
      </item>
    </channel></rss>"""
    items = parse_argo_rss(rss, _sample_school())
    assert len(items) == 1
    assert items[0].source_id == "4815000"
    assert "ADEE" in items[0].title


def test_parse_spaggiari_html():
    html = """
    <table>
      <tr>
        <td>01/12/2026</td>
        <td><a href="/albo-online/atto/123.pdf">Avviso interpello supplenza primaria EEEE</a></td>
      </tr>
    </table>
    """
    items = parse_spaggiari_html(html, "https://www.icmarconiantonelli.edu.it/albo-online", _sample_school())
    assert len(items) == 1
    assert items[0].published_at == "01/12/2026"
    assert items[0].pdf_urls == ["https://www.icmarconiantonelli.edu.it/albo-online/atto/123.pdf"]


def test_parse_spaggiari_bootstrap_cards():
    html = """
    <div class="media-body overflow-hidden">
      Protocollo 15534/2026 del 30/11/2026
      <h3 class="media-heading mb-2 text-break">INDIVIDUA SUPPLENZA BREVE PRIMARIA SOSTEGNO FINO AL 25/04/2026 - CRAVERO ALICE CLIVE</h3>
      <ul class="list-group">
        <li class="list-group-item"><label>Pubblicato il:</label> <strong>01/12/2026</strong></li>
        <li class="list-group-item mb-2">
          <div class="box-allegato-new"><p class="box-allegato-titolo">decreto.pdf</p>
            <a href="https://web.spaggiari.eu/sdg2/Documenti/TOME0078/abc123" title="Visualizza allegato">Vedi</a>
            <a href="https://web.spaggiari.eu/sdg2/Documenti/TOME0078/abc123?download=1" title="Scarica allegato">Scarica</a>
          </div>
        </li>
      </ul>
    </div>
    <div class="media-body overflow-hidden">
      Protocollo 15346/2026 del 27/11/2026
      <h3 class="media-heading mb-2 text-break">SUPPLENZA BREVE PRIMARIA SOSTEGNO FINO AL 25/04/2027</h3>
      <ul class="list-group">
        <li class="list-group-item"><label>Pubblicato il:</label> <strong>27/11/2026</strong></li>
        <li class="list-group-item mb-2">
          <div class="box-allegato-new"><p class="box-allegato-titolo">USR PIEMONTE_27-11-26.pdf</p>
            <a href="https://web.spaggiari.eu/sdg2/Documenti/TOME0078/8agigs867o" title="Visualizza allegato">Vedi</a>
            <a href="https://web.spaggiari.eu/sdg2/Documenti/TOME0078/8agigs867o?download=1" title="Scarica allegato">Scarica</a>
          </div>
        </li>
      </ul>
    </div>
    """
    items = parse_spaggiari_html(html, "https://www.icmarconiantonelli.edu.it/albo-online", _sample_school())
    assert len(items) == 2
    assert items[0].title.startswith("INDIVIDUA SUPPLENZA")
    assert items[1].title == "SUPPLENZA BREVE PRIMARIA SOSTEGNO FINO AL 25/04/2027"
    assert items[1].published_at == "27/11/2026"
    assert items[1].url == "https://web.spaggiari.eu/sdg2/Documenti/TOME0078/8agigs867o"
    assert items[1].pdf_urls == ["https://web.spaggiari.eu/sdg2/Documenti/TOME0078/8agigs867o"]
    assert "USR PIEMONTE_27-11-26.pdf" in items[1].snippet

    assert not is_interpello_candidate(items[0].title, items[0].snippet)
    assert is_interpello_candidate(items[1].title, items[1].snippet)
    assert extract_matching_classes(items[1].title, ["EEEE", "ADEE", "A011", "A012"]) == ["ADEE"]


def test_parse_ust_torino_and_trapani():
    to_html = """<main><article>
      <a href="https://www.istruzionepiemonte.it/torino/2026/11/27/interpello-adee-torino/">
        Interpello nazionale sostegno primaria ADEE
      </a>
    </article></main>"""
    to_items = parse_ust_torino_html(to_html)
    assert len(to_items) == 1
    assert to_items[0].published_at == "2026-11-27"

    tp_posts = [
        {
            "id": 99,
            "date": "2026-11-28T10:00:00",
            "link": "https://tp.usr.sicilia.it/interpello-a012-marsala/",
            "title": {"rendered": "Interpello &#8211; Classe A012 Marsala"},
            "content": {"rendered": "<p>Scadenza 03/12/2026</p><a href='https://tp.usr.sicilia.it/doc.pdf'>PDF</a>"},
        }
    ]
    tp_items = parse_ust_trapani_posts(tp_posts)
    assert len(tp_items) == 1
    assert tp_items[0].title == "Interpello – Classe A012 Marsala"
    assert tp_items[0].pdf_urls == ["https://tp.usr.sicilia.it/doc.pdf"]


def test_parse_ust_torino_servizi_table():
    html = """
    <table>
      <tr>
        <td>Codice meccanografico Istituo Scolastico*</td>
        <td>Denominazione Istituo Scolastico*</td>
        <td>Classe di concorso*</td>
        <td>Tipo Cattedra*</td>
        <td>Corso*</td>
        <td>Durata Supplenza*</td>
        <td>Data Interpello*</td>
        <td>Interpello*</td>
        <td>Stato interpello*</td>
        <td>Data Scadenza Interpello*</td>
        <td>Note</td>
        <td>Data Canc</td>
      </tr>
      <tr>
        <td>TOIC85300X</td>
        <td>IC G. RODARI – BRANDIZZO</td>
        <td>EEEE - PRIMARIA</td>
        <td>Interna</td>
        <td>Diurno</td>
        <td>Disponibile fino a 10 giorni</td>
        <td>01/12/2026</td>
        <td><input type="hidden" name="progr" value="4635"><input type="submit" value="Stampa 4635"></td>
        <td>aperto</td>
        <td>21/12/2026</td>
        <td>-</td>
        <td>-</td>
      </tr>
      <tr>
        <td>TOIC8AY00L</td>
        <td>Istituto Comprensivo Aldo Palazzeschi</td>
        <td>EEEE - PRIMARIA</td>
        <td>Interna</td>
        <td>Diurno</td>
        <td>Disponibile fino a 10 giorni</td>
        <td>30/11/2026</td>
        <td><input type="hidden" name="progr" value="4607"><input type="submit" value="Stampa 4607"></td>
        <td>aperto</td>
        <td>01/12/2026</td>
        <td>-</td>
        <td>-</td>
      </tr>
      <tr>
        <td>TOIC8AM009</td>
        <td>ISTITUTO COMPRENSIVO CARMAGNOLA 3</td>
        <td>EEEE - PRIMARIA</td>
        <td>Interna</td>
        <td>Diurno</td>
        <td>Disponibile fino a 10 giorni</td>
        <td>30/11/2026</td>
        <td></td>
        <td>chiuso</td>
        <td>30/11/2026</td>
        <td>-</td>
        <td>-</td>
      </tr>
    </table>
    """
    items = parse_ust_torino_servizi_html(html)
    assert len(items) == 2
    assert items[0].school_code == "TOIC85300X"
    assert items[1].school_code == "TOIC8AY00L"
    assert items[1].url.endswith("#interpello-4607")
    assert items[1].deadline_hint == "01/12/2026"

    torino_city_codes = {"TOIC8AY00L"}
    ok_city, _ = classify_ust_zone("torino_city", items[1].detail_text, torino_city_codes, [])
    ok_brandizzo, _ = classify_ust_zone("torino_city", items[0].detail_text, torino_city_codes, [])
    assert ok_city
    assert not ok_brandizzo
    assert extract_matching_classes(items[1].detail_text, ["EEEE", "ADEE", "A011", "A012"]) == ["EEEE"]


def test_domain_fallback_urls_and_school_overrides():
    assert domain_fallback_urls("https://www.bossomonti.gov.it") == [
        "https://www.bossomonti.edu.it",
        "https://www.bossomonti.it",
    ]
    assert domain_fallback_urls("https://www.icgaribaldisalemi.it") == [
        "https://www.icgaribaldisalemi.edu.it",
    ]
    assert domain_fallback_urls("https://www.scuola.edu.it") == []

    csv_data = (
        "ANNOSCOLASTICO,CODICEISTITUTORIFERIMENTO,CODICESCUOLA,DENOMINAZIONEISTITUTORIFERIMENTO,DESCRIZIONECOMUNE,PROVINCIA,DESCRIZIONETIPOLOGIAGRADOISTRUZIONESCUOLA,SITOWEBSCUOLA\n"
        "202627,TPIC829001,TPIC829001,I.C. GARIBALDI,SALEMI,TRAPANI,ISTITUTO COMPRENSIVO,www.icgaribaldisalemi.it\n"
    )
    cfg = AppConfig(
        zones={"trapani_prov": ZoneConfig(enabled=True, label="Trapani", provincia="TRAPANI", comune=None)},
        mim_dataset_url="https://example.org/test.csv",
        mim_catalog_url="https://example.org/cat",
        school_url_overrides={"tpic829001": "https://icgaribaldisalemi.edu.it/"},
    )
    schools = parse_mim_csv(csv_data, cfg)
    assert len(schools) == 1
    assert schools[0].website_url == "https://icgaribaldisalemi.edu.it/"
    assert "https://www.icgaribaldisalemi.it" in schools[0].extra_urls
