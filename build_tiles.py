#!/usr/bin/env python3
"""
Gare-Toi Facile — préparation des données de toute la France.

Entrée : un ou plusieurs fichiers GeoJSON-seq produits par
    osmium export <fichier>.pbf -f geojsonseq -a type,id
Sortie : public/t/<catégorie>/<carré>.json   (un fichier par carré de 0,25°)
         public/meta.json                    (date, nombre de lieux)
         public/_headers                     (CORS + cache pour Cloudflare)

Chaque fichier de carré contient une liste compacte :
    [type, id, latitude, longitude, {étiquettes utiles}]
L'application lit seulement les carrés autour de l'utilisateur.

Uniquement la bibliothèque standard de Python : aucune installation requise.
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import sys

CELL = 0.25          # taille d'un carré, en degrés (~28 km × 18-20 km en France)
MAX_FILES = 19500    # limite Cloudflare (offre gratuite) : 20 000 fichiers

# Étiquettes conservées (celles que l'application affiche ou filtre)
KEEP = {
    'name', 'amenity', 'parking', 'parking_space', 'fee', 'fee:conditional', 'charge:conditional',
    'opening_hours', 'capacity', 'capacity:disabled', 'access', 'wheelchair', 'changing_table',
    'covered', 'bicycle_parking', 'network', 'brand', 'operator', 'route_ref', 'railway', 'station',
    'subway', 'tram', 'train', 'bus', 'highway', 'public_transport', 'charging_station:output',
    'maxpower', 'phone', 'contact:phone', 'website', 'contact:website', 'addr:housenumber',
    'addr:street', 'addr:city', 'rental', 'healthcare', 'social_facility', 'building', 'shop',
}
SOCKET = re.compile(r'^socket:[a-z0-9_]+(:output)?$')
RESTOS = re.compile(r'restos? du c(œ|oe)ur', re.I)
BRAND = re.compile(r'^(carrefour|lidl)', re.I)
CROUS = re.compile(r'crous', re.I)


def categories(t):
    """Renvoie les catégories de l'application auxquelles appartient ce lieu."""
    if t.get('access') in ('private', 'no'):
        return []
    am = t.get('amenity', '')
    cats = []
    if am == 'parking' or (am == 'parking_space' and t.get('parking_space') == 'disabled'):
        cats.append('park')
    if am == 'charging_station':
        cats.append('charge')
    if am in ('bicycle_rental', 'bicycle_parking'):
        cats.append('bike')
    if am in ('kick-scooter_rental', 'kick-scooter_parking', 'small_electric_vehicle_parking') or \
            (am == 'bicycle_rental' and 'scooter' in t.get('rental', '')):
        cats.append('scoot')
    if t.get('highway') == 'bus_stop' or t.get('railway') in ('station', 'halt', 'tram_stop') or \
            t.get('public_transport') == 'station':
        cats.append('transit')
    if am == 'toilets':
        cats.append('wc')
    if am == 'pharmacy' or t.get('healthcare') == 'pharmacy':
        cats.append('pharma')
    if t.get('building') == 'dormitory' or am in ('dormitory', 'student_accommodation') or \
            (t.get('building') in ('residential', 'apartments', 'yes') and CROUS.search(t.get('operator', ''))):
        cats.append('student')
    if t.get('social_facility') in ('food_bank', 'soup_kitchen') or \
            (am in ('social_facility', 'community_centre') and RESTOS.search(t.get('name', ''))):
        cats.append('food')
    if t.get('shop') and (BRAND.search(t.get('brand', '')) or BRAND.search(t.get('name', ''))):
        cats.append('shop')
    return cats


def centre(geom):
    """Point représentatif : le point lui-même, ou la moyenne du contour extérieur."""
    g = geom.get('type')
    c = geom.get('coordinates')
    if not c:
        return None
    if g == 'Point':
        pts = [c]
    elif g == 'LineString':
        pts = c
    elif g == 'Polygon':
        pts = c[0]
    elif g == 'MultiPolygon':
        pts = c[0][0]
    elif g == 'MultiLineString':
        pts = c[0]
    else:
        return None
    if not pts:
        return None
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    lon = sum(p[0] for p in pts) / len(pts)
    lat = sum(p[1] for p in pts) / len(pts)
    return lat, lon


def cell_key(lat, lon):
    return f'{math.floor(lat / CELL)}_{math.floor(lon / CELL)}'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('inputs', nargs='+', help='fichiers .geojsonseq')
    ap.add_argument('--out', default='public')
    args = ap.parse_args()

    tiles = {}      # (cat, clé) -> liste
    seen = set()    # (type, id) déjà traités (fichiers qui se recouvrent)
    counts = {}
    read = 0
    for path in args.inputs:
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip().lstrip('\x1e')
                if not line:
                    continue
                read += 1
                try:
                    feat = json.loads(line)
                except ValueError:
                    continue
                props = feat.get('properties') or {}
                otype = str(props.get('@type', 'node'))[:1]   # n, w ou r
                oid = props.get('@id')
                key = (otype, oid)
                if oid is None or key in seen:
                    continue
                tags = {k: v for k, v in props.items() if not k.startswith('@')}
                cats = categories(tags)
                if not cats:
                    continue
                pos = centre(feat.get('geometry') or {})
                if not pos:
                    continue
                seen.add(key)
                lat, lon = pos
                small = {k: str(v)[:200] for k, v in tags.items() if k in KEEP or SOCKET.match(k)}
                rec = [otype, oid, round(lat, 6), round(lon, 6), small]
                ck = cell_key(lat, lon)
                for c in cats:
                    tiles.setdefault((c, ck), []).append(rec)
                    counts[c] = counts.get(c, 0) + 1

    nfiles = len(tiles) + 2
    print(f'{read} objets lus, {len(seen)} lieux gardés, {len(tiles)} fichiers de carrés', file=sys.stderr)
    if nfiles > MAX_FILES:
        sys.exit(f'Trop de fichiers ({nfiles}) pour l\'offre gratuite Cloudflare : augmentez CELL.')

    out = args.out
    if os.path.isdir(os.path.join(out, 't')):
        shutil.rmtree(os.path.join(out, 't'))
    for (c, ck), recs in tiles.items():
        d = os.path.join(out, 't', c)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, ck + '.json'), 'w', encoding='utf-8') as f:
            json.dump(recs, f, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(out, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump({'date': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'), 'cell': CELL,
                   'counts': counts, 'files': len(tiles),
                   'source': 'OpenStreetMap contributors (ODbL) via Geofabrik'}, f, ensure_ascii=False)
    with open(os.path.join(out, '_headers'), 'w', encoding='utf-8') as f:
        f.write('/*\n  Access-Control-Allow-Origin: *\n'
                '/t/*\n  Cache-Control: public, max-age=86400\n'
                '/meta.json\n  Cache-Control: public, max-age=3600\n')
    print(json.dumps(counts, ensure_ascii=False), file=sys.stderr)


if __name__ == '__main__':
    main()
