#!/usr/bin/env python3
"""Contrôle d'un build Hugo AVANT de le laisser partir : `public/` est-il un site sain ?

POURQUOI. Hugo sort en succès sur beaucoup de builds cassés : un gabarit qui ne rend
plus rien, un format de sortie vidé, un JSON tronqué. Le 14/10/2026, une montée du thème
a cessé de publier le site pendant 19 jours ; d'autres montées auraient pu, à l'inverse,
publier un site VIDE sans la moindre erreur. Les montées du thème et des actions sont
désormais fusionnées automatiquement quand la CI est verte
(.github/workflows/dependabot-fusion.yaml) : il faut donc que « verte » veuille dire
quelque chose. Ce script est ce contrôle.

Il vérifie ce qu'un visiteur, l'application mobile et les moteurs lisent vraiment :
  1. les pages attendues existent (accueil, 404, une page par fiche de `content/`) ;
  2. les flux JSON sont valides et tiennent leur contrat (`app-v1.json` surtout : il
     part sur des téléphones qui ne se mettent pas à jour) ;
  3. les XML sont bien formés (sitemaps, flux ATS, RSS) ;
  4. une fiche d'offre ouverte porte ses éléments essentiels : le bloc « Candidater »,
     le JSON-LD JobPosting, le lien vers le PDF officiel.

Il ne juge PAS le rendu visuel, ni l'accessibilité, ni les liens (lychee s'en charge).

Bibliothèque standard uniquement : il doit tourner sur un runner nu, et rester
exécutable à la main : `python3 scripts/controle_build.py public content`.
Sortie : 0 si tout va bien, 1 sinon, avec une ligne `::error::` par défaut constaté.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Contrat de /app-v1.json (avps-app/docs/contrat-flux-app.md) : on peut AJOUTER un
# champ, jamais en retirer. Cette liste est donc un plancher, pas une égalité.
CHAMPS_APP = {
    "ref", "titre", "url", "resume", "famille", "theme", "couleur", "couleur_claire",
    "collectivite", "commune", "province", "corps", "metier", "publiee", "modifiee",
    "cloture", "cloture_initiale", "dispo", "lat", "lon", "banniere", "logo", "pdf",
    "ouverte",
}

# XML qui doivent exister ET se lire. Le RSS de l'accueil s'appelle index.xml.
XML_ATTENDUS = ["sitemap-index.xml", "jobs-sitemap.xml", "sitemap.xml", "flux_ats.xml", "index.xml"]

erreurs: list[str] = []
infos: list[str] = []


def erreur(message: str) -> None:
    erreurs.append(message)


def _front_matter(fichier: Path) -> dict[str, str]:
    """Clés simples `cle: "valeur"` du front-matter YAML. Pas de dépendance à PyYAML :
    on ne lit que des scalaires de premier niveau, ce que les fiches utilisent."""
    texte = fichier.read_text(encoding="utf-8", errors="replace")
    if not texte.startswith("---"):
        return {}
    fin = texte.find("\n---", 3)
    bloc = texte[3:fin if fin != -1 else len(texte)]
    champs = {}
    for ligne in bloc.splitlines():
        trouve = re.match(r"^([A-Za-z_]+):\s*(.*)$", ligne)
        if trouve:
            champs[trouve[1]] = trouve[2].strip().strip('"').strip("'")
    return champs


def _lire_json(chemin: Path):
    if not chemin.is_file():
        erreur(f"{chemin} est absent du build")
        return None
    try:
        return json.loads(chemin.read_text(encoding="utf-8"))
    except ValueError as e:
        erreur(f"{chemin} n'est pas un JSON valide : {e}")
        return None


def controler_pages(public: Path, content: Path) -> list[Path]:
    """Une page par fiche de `content/`. Renvoie les fiches trouvées."""
    for nom in ("index.html", "404.html"):
        if not (public / nom).is_file() or (public / nom).stat().st_size < 1000:
            erreur(f"{nom} est absent ou quasi vide")
    accueil = (public / "index.html").read_text(encoding="utf-8", errors="replace") if (public / "index.html").is_file() else ""
    if accueil and not re.search(r'<html[^>]*\blang="?fr', accueil):
        erreur("la page d'accueil n'annonce plus lang=fr")

    fiches = [
        f for f in content.rglob("*.md")
        if not f.name.startswith("_") and _front_matter(f).get("ref")
    ]
    if not fiches:
        erreur(f"aucune fiche d'offre trouvée dans {content} : mauvais dossier ?")
        return fiches
    manquantes = []
    for fiche in fiches:
        relatif = fiche.relative_to(content).with_suffix("")
        # Hugo met les chemins en minuscules (disablePathToLower n'est pas activé).
        page = public / str(relatif).lower() / "index.html"
        if not page.is_file():
            manquantes.append(str(relatif))
    if manquantes:
        erreur(f"{len(manquantes)} fiche(s) sur {len(fiches)} sans page dans le build, "
               f"dont {manquantes[:5]}")
    infos.append(f"{len(fiches)} fiches dans content/, {len(fiches) - len(manquantes)} pages rendues")
    return fiches


def controler_flux_app(public: Path, fiches: list[Path]) -> list[dict]:
    flux = _lire_json(public / "app-v1.json")
    if not isinstance(flux, dict):
        return []
    if flux.get("version") != 1:
        erreur(f"app-v1.json : version {flux.get('version')!r}, 1 attendu")
    try:
        dt.datetime.fromisoformat(str(flux.get("genere_le")))
    except ValueError:
        erreur(f"app-v1.json : genere_le illisible ({flux.get('genere_le')!r})")
    offres = flux.get("offres")
    if not isinstance(offres, list):
        erreur("app-v1.json : `offres` n'est pas une liste")
        return []
    if flux.get("nombre") != len(offres):
        erreur(f"app-v1.json : nombre={flux.get('nombre')} mais {len(offres)} offres listées")
    refs = [o.get("ref") for o in offres if isinstance(o, dict)]
    if len(refs) != len(set(refs)):
        erreur("app-v1.json : des références en double")
    for offre in offres:
        if not isinstance(offre, dict):
            erreur("app-v1.json : une offre n'est pas un objet")
            break
        manquants = CHAMPS_APP - offre.keys()
        if manquants:
            erreur(f"app-v1.json : champs retirés du contrat sur {offre.get('ref')} : "
                   f"{sorted(manquants)} (une application déjà installée les lit)")
            break
        if not offre.get("ref") or not offre.get("titre") or not str(offre.get("url", "")).startswith("/"):
            erreur(f"app-v1.json : offre sans ref, titre ou url ({offre.get('ref')!r})")
            break
    if len(offres) > len(fiches):
        erreur(f"app-v1.json liste {len(offres)} offres pour {len(fiches)} fiches")

    # S'il existe dans content/ des fiches manifestement ouvertes, le flux ne peut pas
    # être vide. On ne recalcule PAS la règle « offre ouverte » (elle a déjà trop de
    # copies) : on prend un critère large, non archivée et clôture dans plus de 2 jours.
    seuil = (dt.date.today() + dt.timedelta(days=2)).isoformat()
    surement_ouvertes = sum(
        1 for f in fiches
        if (fm := _front_matter(f)).get("archive") != "true"
        and len(fm.get("date_cloture", "")) == 10 and fm["date_cloture"] > seuil
    )
    if surement_ouvertes and len(offres) < surement_ouvertes * 0.8:
        erreur(f"app-v1.json ne liste que {len(offres)} offres alors que {surement_ouvertes} "
               "fiches non archivées clôturent dans plus de deux jours")
    infos.append(f"app-v1.json : {len(offres)} offres ouvertes ({surement_ouvertes} sûrement ouvertes dans content/)")
    return [o for o in offres if isinstance(o, dict)]


def controler_offres_json(public: Path) -> None:
    """/offres.json : index lu par le site. Son contenu a varié (toutes les offres, puis
    de simples compteurs) : on n'exige que son socle."""
    index = _lire_json(public / "offres.json")
    if not isinstance(index, dict):
        return
    if "genere_le" not in index or not isinstance(index.get("nombre"), int):
        erreur("offres.json : `genere_le` ou `nombre` (entier) manquant")
    offres = index.get("offres")
    if isinstance(offres, list) and any(not isinstance(o, dict) or not o.get("url") for o in offres):
        erreur("offres.json : une offre sans url")
    infos.append(f"offres.json : nombre={index.get('nombre')}")


def controler_xml(public: Path, nb_ouvertes: int) -> None:
    for nom in XML_ATTENDUS:
        chemin = public / nom
        if not chemin.is_file():
            erreur(f"{nom} est absent du build")
            continue
        try:
            racine = ET.parse(chemin).getroot()
        except ET.ParseError as e:
            erreur(f"{nom} est mal formé : {e}")
            continue
        if nom == "jobs-sitemap.xml" and nb_ouvertes and len(racine) == 0:
            erreur("jobs-sitemap.xml est vide alors que des offres sont ouvertes")
        if nom == "flux_ats.xml" and nb_ouvertes and len(list(racine.iter())) < nb_ouvertes:
            erreur(f"flux_ats.xml ne contient presque rien pour {nb_ouvertes} offres ouvertes")
    infos.append(f"{len(XML_ATTENDUS)} fichiers XML bien formés")


def controler_fiches(public: Path, offres: list[dict]) -> None:
    """Chaque offre OUVERTE du flux : page, éléments essentiels, JSON-LD à côté."""
    sans_candidater, sans_jsonld, sans_pdf, json_vides, absentes = [], [], [], [], []
    for offre in offres:
        dossier = public / str(offre.get("url", "")).strip("/")
        page = dossier / "index.html"
        if not page.is_file():
            absentes.append(offre.get("ref"))
            continue
        html = page.read_text(encoding="utf-8", errors="replace")
        # Le HTML est minifié : les guillemets d'attribut peuvent avoir disparu.
        if not re.search(r'id="?candidater', html):
            sans_candidater.append(offre.get("ref"))
        if "application/ld+json" not in html or "JobPosting" not in html:
            sans_jsonld.append(offre.get("ref"))
        pdf = str(offre.get("pdf") or "")
        if pdf and pdf not in html and pdf.replace("&", "&amp;") not in html:
            sans_pdf.append(offre.get("ref"))
        # Données structurées servies à côté de la fiche : /famille/reference/index.json
        donnees = _lire_json(dossier / "index.json")
        if isinstance(donnees, dict) and donnees.get("@type") != "JobPosting":
            json_vides.append(offre.get("ref"))

    total = len(offres)
    for liste, libelle in (
        (absentes, "sans page HTML"),
        (sans_candidater, "sans bloc « Candidater » (id=candidater)"),
        (sans_jsonld, "sans JSON-LD JobPosting dans la page"),
        (sans_pdf, "sans lien vers le PDF officiel"),
    ):
        if liste:
            erreur(f"{len(liste)} offre(s) ouverte(s) sur {total} {libelle}, dont {liste[:5]}")
    # Quelques fiches anciennes n'ont pas de JSON de données : on tolère une minorité,
    # pas la disparition du format de sortie.
    if total and len(json_vides) > total * 0.2:
        erreur(f"{len(json_vides)} index.json sur {total} ne sont pas des JobPosting, dont {json_vides[:5]}")
    infos.append(f"{total} fiches ouvertes contrôlées ({len(json_vides)} index.json sans JobPosting)")


def main(argv: list[str]) -> int:
    public = Path(argv[1] if len(argv) > 1 else "public")
    content = Path(argv[2] if len(argv) > 2 else "content")
    if not public.is_dir():
        print(f"::error::{public} n'existe pas : le build n'a rien produit.")
        return 1

    fiches = controler_pages(public, content)
    offres = controler_flux_app(public, fiches)
    controler_offres_json(public)
    controler_xml(public, len(offres))
    controler_fiches(public, offres)

    for info in infos:
        print(f"  · {info}")
    if erreurs:
        for message in erreurs:
            print(f"::error::{message}")
        print(f"❌ Build refusé : {len(erreurs)} défaut(s).")
        return 1
    print("✅ Build sain.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
