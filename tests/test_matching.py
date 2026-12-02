"""Test unitari per matching classi di concorso, esclusioni, filtro geografico e metadati."""

from datetime import datetime

from autointerpelli.matching import (
    classify_ust_zone,
    compute_dedup_key,
    extract_matching_classes,
    extract_metadata,
    is_interpello_candidate,
    is_notice_open,
    parse_date_iso,
    parse_deadline_iso,
)

TARGETS = ["EEEE", "ADEE", "A011", "A012", "ADSS"]


def test_candidate_detection_positive_and_negative():
    assert is_interpello_candidate("Avviso di interpello per supplenza scuola primaria ADEE")
    assert is_interpello_candidate("Ricerca supplente classe di concorso A-12 fino al 20/12")
    assert is_interpello_candidate("Bando di interpello urgente A011")
    assert is_interpello_candidate("SUPPLENZA BREVE PRIMARIA SOSTEGNO FINO AL 25/04/2027")

    # Esclusioni forti post-selezione e ATA
    assert not is_interpello_candidate("Individuazione a seguito interpello docente Mario Rossi")
    assert not is_interpello_candidate("Individua a seguito di convocazione da MAD INTERPELLO - INS HALILI SONJA")
    assert not is_interpello_candidate("Decreto di individuazione supplente ADEE")
    assert not is_interpello_candidate("Proroga supplenza collaboratore scolastico")
    assert not is_interpello_candidate("Interpello nazionale assistente tecnico AR28")
    assert not is_interpello_candidate("Interpello per copertura posto disponibile DSGA")
    assert not is_interpello_candidate("Graduatoria provvisoria interpello EEEE")
    assert not is_interpello_candidate("Regolamento Interpelli")


def test_extract_matching_classes_codes_and_boundaries():
    assert extract_matching_classes("Interpello classe A-11 e A-12", TARGETS) == ["A011", "A012"]
    assert extract_matching_classes("Posto comune EEEE e sostegno ADEE", TARGETS) == ["EEEE", "ADEE"]
    assert extract_matching_classes("CdC A 11 e A 12", TARGETS) == ["A011", "A012"]
    assert extract_matching_classes("Classe di concorso a.012", TARGETS) == ["A012"]
    assert extract_matching_classes("Interpello AS12 e AS-11 superiori", TARGETS) == ["A011", "A012"]
    assert extract_matching_classes("SUPPLENZA BREVE PRIMARIA SOSTEGNO FINO AL 25/04/2027", TARGETS) == ["ADEE"]

    # Falsi positivi evitati
    assert extract_matching_classes("Supplenza fino a 11 ore settimanali A022", TARGETS) == []
    assert extract_matching_classes("Supplenza AM12 secondaria I grado", TARGETS) == []
    assert extract_matching_classes("Supplenza fino a 12 giorni classe A013", TARGETS) == []
    assert extract_matching_classes("Interpello posto di sostegno ADAA infanzia", TARGETS) == []
    assert extract_matching_classes("Interpello scuola infanzia posto comune AAAA", TARGETS) == []
    assert extract_matching_classes("Interpello lingua inglese primaria EEIL", TARGETS) == []


def test_extract_matching_classes_textual_synonyms():
    assert extract_matching_classes(
        "Avviso ricerca docente scuola primaria posto comune", TARGETS
    ) == ["EEEE"]
    assert extract_matching_classes(
        "Interpello per posto di sostegno nella scuola primaria", TARGETS
    ) == ["ADEE"]
    assert extract_matching_classes(
        "Supplenza per Discipline letterarie e latino al liceo", TARGETS
    ) == ["A011"]
    assert extract_matching_classes(
        "Supplenza per Discipline letterarie negli istituti superiori", TARGETS
    ) == ["A012"]
    # A022 (primo grado) NON deve matchare A012
    assert extract_matching_classes(
        "Supplenza per Discipline letterarie scuola secondaria di primo grado", TARGETS
    ) == []


def test_classify_ust_torino_city():
    codes = {"TOIC8CD00E", "TOIS01800R"}
    names = ["i.c. baricco - to", "einstein"]

    ok, com = classify_ust_zone(
        "torino_city",
        "Interpello ADEE presso I.C. Baricco (TOIC8CD00E) Torino",
        codes,
        names,
    )
    assert ok and com == "TORINO"

    # Fuori provincia (Empoli FI, Mondovì CN)
    ok_fi, _ = classify_ust_zone(
        "torino_city",
        "Interpello su territorio nazionale C.D.C. A041 Istituto Ferraris Brunelleschi Empoli (FI)",
        codes,
        names,
    )
    assert not ok_fi

    ok_cn, _ = classify_ust_zone(
        "torino_city",
        "INTERPELLO Nazionale I.S. Giolitti Bellisario Paire di Mondovì (CN)",
        codes,
        names,
    )
    assert not ok_cn

    # Comune provincia Torino ma NON Torino città
    ok_riv, _ = classify_ust_zone(
        "torino_city",
        "Interpello scuola primaria EEEE presso I.C. Rivalta di Torino",
        codes,
        names,
    )
    assert not ok_riv

    # Zona dedicata Grugliasco
    ok_gru, com_g = classify_ust_zone(
        "grugliasco",
        "Interpello ADEE presso I.C. 66 Martiri di Grugliasco (TOIC86200P)",
        {"TOIC86200P"},
        ["i.c. 66 martiri"],
    )
    assert ok_gru and com_g == "GRUGLIASCO"
    ok_gru_to, _ = classify_ust_zone(
        "grugliasco",
        "Interpello EEEE presso I.C. Baricco Torino (TOIC8CD00E)",
        {"TOIC86200P"},
        ["i.c. 66 martiri"],
    )
    assert not ok_gru_to


def test_classify_ust_trapani_prov():
    codes = {"TPIC81700P"}
    names = ['i.c. "m.nuccio"']

    ok_marsala, com_m = classify_ust_zone(
        "trapani_prov",
        "Interpello sostegno scuola primaria ADEE I.C. Mario Nuccio di Marsala",
        codes,
        names,
    )
    assert ok_marsala and com_m == "MARSALA"

    ok_alcamo, com_a = classify_ust_zone(
        "trapani_prov",
        "Avviso interpello A012 Alcamo",
        codes,
        names,
    )
    assert ok_alcamo and com_a == "ALCAMO"

    # Fuori provincia (Cagliari CA, Arezzo AR, Mondovì CN)
    ok_ca, _ = classify_ust_zone(
        "trapani_prov",
        "INTERPELLO PER SUPPLENZA CPIA N. 1 CAGLIARI (CACT708004) (CA)",
        codes,
        names,
    )
    assert not ok_ca

    ok_ar, _ = classify_ust_zone(
        "trapani_prov",
        "INTERPELLO PRESSO IL LICEO F. PETRARCA DI AREZZO nazionale",
        codes,
        names,
    )
    assert not ok_ar


def test_extract_metadata_and_dedup():
    txt = (
        "Avviso interpello A012 per 18 ore settimanali fino al 20/12/2026. "
        "Presentazione domande entro il 03/12/2026 ore 12:00 tramite "
        "https://madinterpello.portaleargo.it/istanza?id=99."
    )
    meta = extract_metadata(txt)
    assert "03/12/2026" in meta["deadline"]
    assert "18 ore settimanali" in meta["hours_info"]
    assert meta["apply_url"].startswith("https://madinterpello.portaleargo.it")

    k1 = compute_dedup_key("TOIC8CD00E", "I.C. BARICCO", ["ADEE", "EEEE"])
    k2 = compute_dedup_key("TOIC8CD00E", "Istituto Comprensivo Baricco - TO", ["EEEE", "ADEE"])
    assert k1 == k2


def test_adss_exclusions_and_date_parsing():
    assert extract_matching_classes("Interpello posto di sostegno ADSS", TARGETS) == ["ADSS"]
    assert extract_matching_classes(
        "Avviso interpello sostegno scuola secondaria di secondo grado", TARGETS
    ) == ["ADSS"]
    assert extract_matching_classes(
        "Supplenza sostegno istituto superiore 18 ore", TARGETS
    ) == ["ADSS"]

    assert not is_interpello_candidate(
        "https://www.vittorinodafeltre.edu.it/wp-content/uploads/2025/10/INTERPELLO_-_Criteri_Graduazione_Interpelli_signed.pdf"
    )
    assert not is_interpello_candidate("Allegato-1-Interpello")

    assert parse_date_iso("27/11/2026") == "2026-11-27"
    assert parse_date_iso("Tue, 1 Dec 2026 09:00:00 +0100") == "2026-12-01"
    assert parse_date_iso("27 novembre 2026") == "2026-11-27"

    assert parse_deadline_iso("17:00 del 02/12/2026") == "2026-12-02T17:00"
    assert parse_deadline_iso("02/12/2026") == "2026-12-02T23:59"
    assert parse_deadline_iso("le ore 13.00", "2026-12-01") == "2026-12-01T13:00"

    now = datetime(2026, 12, 1, 15, 0)
    assert is_notice_open("2026-12-01", "2026-12-02T12:00", now)
    assert not is_notice_open("2026-11-20", "2026-11-30T12:00", now)
    assert is_notice_open("2026-11-28", "", now)
    assert not is_notice_open("2026-10-12", "", now)
    assert not is_notice_open("", "", now)
