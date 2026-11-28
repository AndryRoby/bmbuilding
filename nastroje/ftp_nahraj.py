#!/usr/bin/env python3
"""Nahratie ostrého webu na bmbuilding.sk (hosting WebHouse, FTP s explicitným TLS): len zmenené súbory, nič nemaže.

Od 26. 11. 2026 beží bmbuilding.sk na hostingu WebHouse a workflow Obsah nasadzoval len náhľad na GitHub Pages; nová
realizácia z Facebooku išla na doménu až ručným nahratím (SPUSTENIE-FTP.md v priečinku klienta, časti 8 a 9). Tento
nástroj to robí sám v úlohe ftp workflowu Obsah a na PC dvojklikom ako záloha (Fable, 28. 11. 2026).

Stav naposledy nahratého webu je v repozitári, .github/ftp/stav.json: commit kódu (kod), commit a strom obsahu
(obsah, obsah_strom), zoznam súborov zostavy s odtlačkami z build.py (subory) a súbory, ktoré na serveri ostali, hoci
v zostave už nie sú (ostali_na_serveri). Zostava sa nestavia z pracovného stromu, ale z gitu:
  - všetko zo schváleného commitu kod (build.py, sablona/, fotky-web/, obsah),
  - z novších commitov len súbory, ktoré zmenil automat obsahu (správa „obsah: aktualizácia z arling-obsah“, autor
    github-actions[bot]), a to z HEAD.
Iná zmena webu (dizajn, oprava, ručná úprava obsahu) ide na doménu len ručným behom s --kod head po Andrejovom súhlase.

  python nastroje/ftp_nahraj.py priprav --pracovny DIR [--rezim auto|bez-prihlasenia|sucho|ostro] [--kod schvaleny|head]
  python nastroje/ftp_nahraj.py nahraj --pracovny DIR [--heslo-z-okna]
  python nastroje/kontrola_spustenia.py --web DIR/web-ftp
  python nastroje/ftp_nahraj.py uloz --pracovny DIR
  python nastroje/ftp_nahraj.py cely [--pracovny DIR]       # PC: všetko naraz z origin/main, heslo z okna

priprav zostaví web (build.py --hosting apache), porovná ho so stavom a zapíše DIR/plan.json: čo nahrať (nové a zmenené
súbory, .htaccess vždy posledný), čo v zostave už nie je (na serveri ostane) a čo sa ďalej robí (rozhodnutie). nahraj
sa prihlási (FTP_POUZIVATEL a FTP_HESLO z prostredia, na PC heslo z okna), overí, že server zodpovedá stavu, a pri
ostrom behu nahrá súbory, každý skontroluje príkazom SIZE a nahraté overí naživo cez https. uloz zapíše nový stav
commitom do main (len .github/ftp/, [skip ci]), keď je všetko nahraté. Pri zlom hesle (530) sa ďalší pokus nerobí
(WebHouse po opakovaných pokusoch blokuje IP adresu) a v režime auto sa commitne brzda .github/ftp/zastavene.json;
automatické behy sa potom neprihlásia, kým ju neodstráni úspešný ručný beh ostro v GitHub Actions.
Kódy: 0 hotovo, 1 chyba (nič sa nezapísalo ako hotové), 2 zastavené (rozhodne Fable), 3 zlé heslo.
"""
import argparse
import datetime
import ftplib
import getpass
import hashlib
import http.client
import json
import os
import posixpath
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from pathlib import Path

KOREN = Path(__file__).resolve().parent.parent
HOSTITEL = 'u14.webhouse.sk'
PORT = 21
KOREN_FTP = '/www_root'
DOMENA = 'https://bmbuilding.sk'
STAV = '.github/ftp/stav.json'
BRZDA = '.github/ftp/zastavene.json'
SPRAVA_OBSAHU = 'obsah: aktualizácia z arling-obsah'
BOT_MENO = 'github-actions[bot]'
BOT_EMAIL = '41898282+github-actions[bot]@users.noreply.github.com'
REZIMY = ('auto', 'bez-prihlasenia', 'sucho', 'ostro')
KODY = ('schvaleny', 'head')
PC_PRACOVNY = Path('D:/ARLing-media/klienti/bmbuilding/ftp-pc')
# koreň webu ide na koniec v tomto poradí: úvod, robots.txt, sitemap.xml, llms.txt a .htaccess vždy posledný (zoznam
# povolených mien v koreni až po súboroch, ktoré povoľuje; SPUSTENIE-FTP.md časť 4)
NA_KONIEC = ('index.html', 'robots.txt', 'sitemap.xml', 'llms.txt', '.htaccess')
# mená Joomly vo www_root (spusti-bmb.ps1, 26. 11. 2026); nový súbor zostavy na tomto mieste zastaví beh. robots.txt,
# favicon.ico a .htaccess sú od 26. 11. naše (v stave), tie sa prepisujú ako ostatné súbory zostavy.
JOOMLA = frozenset((
    'administrator', 'api', 'bin', 'cache', 'cli', 'components', 'images', 'includes', 'language', 'layouts',
    'libraries', 'logs', 'media', 'modules', 'plugins', 'templates', 'tmp', '.well-known',
    'index.php', 'configuration.php', 'htaccess.txt', 'web.config.txt', 'LICENSE.txt', 'README.txt', 'robots.txt',
    'robots.txt.dist', 'favicon.ico', '.htaccess', 'error_log', '.user.ini', 'php.ini', 'info.php', 'webhouse.html'))
# súbory, ktoré výstup build.py nemenia: ich zmena nečaká na súhlas (build.py importuje len štandardnú knižnicu a PIL)
BEZ_VPLYVU = ('.github/', 'nastroje/', 'README.md', 'LICENCIE.md', '.gitignore', 'test_build.py')
# meno v zostave a v obsahu: ASCII bez medzier, lomky, CR a LF (príkaz FTP), segment nezačína pomlčkou
SEGMENT = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9_.-]{0,119}')
HEX40 = re.compile(r'[0-9a-f]{40}')
# režim auto (bez človeka): nová realizácia so 16 fotkami je asi 200 súborov a 10 MB; viac znamená zmenu, ktorú
# treba vidieť (dizajn, iné prostredie zostavy), a nahrá ju len ručný beh. Zmiznutých nad 20 ako brzda mazania A3.
MAX_AUTO_SUBOROV = 400
MAX_AUTO_BAJTOV = 80 * 1024 * 1024
MAX_AUTO_ZMIZNUTYCH = 20


class Chyba(Exception):
    """Chyba, pri ktorej sa nič nezapíše ako hotové; ďalší beh porovná znova a nahrá rozdiel (kód 1)."""
    kod = 1


class Zastavene(Chyba):
    """Stav, ktorý posúdi Fable: brzda, limit režimu auto, konflikt commitov, server mimo stavu (kód 2)."""
    kod = 2


class ZleHeslo(Chyba):
    """Server odmietol prihlásenie (530); ďalší pokus sa nerobí (kód 3)."""
    kod = 3


def bezpecna(rel):
    """Relatívna cesta v zostave alebo v obsahu, ktorú možno poslať v príkaze FTP a zapísať na disk."""
    if not isinstance(rel, str) or not 0 < len(rel) <= 400:
        return False
    return all(SEGMENT.fullmatch(c) and c not in ('.', '..') for c in rel.split('/'))


def teraz():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def v_actions():
    return os.environ.get('GITHUB_ACTIONS') == 'true'


def beh_url():
    if v_actions() and os.environ.get('GITHUB_RUN_ID') and os.environ.get('GITHUB_REPOSITORY'):
        return (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ['GITHUB_REPOSITORY']}"
                f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    return ''


def vystup_actions(**hodnoty):
    cesta = os.environ.get('GITHUB_OUTPUT')
    if cesta:
        with open(cesta, 'a', encoding='utf-8') as f:
            for k, v in hodnoty.items():
                f.write(f'{k}={v}\n')


def suhrn(text):
    cesta = os.environ.get('GITHUB_STEP_SUMMARY')
    if cesta:
        with open(cesta, 'a', encoding='utf-8') as f:
            f.write(text.rstrip('\n') + '\n')


def json_bajty(d):
    return (json.dumps(d, ensure_ascii=False, indent=0) + '\n').encode('utf-8')


def citaj_json(cesta):
    return json.loads(Path(cesta).read_text(encoding='utf-8'))


# --- git (len čítanie objektov a commit stavu cez dočasný index; pracovný strom sa nemení) ---------------------------

def git(repo, *args, vstup=None, env=None, ok=(0,)):
    try:
        p = subprocess.run(['git', '-c', 'core.autocrlf=false', '-c', 'core.quotepath=off', *args], cwd=str(repo),
                           input=vstup, capture_output=True, env=env)
    except OSError as e:
        raise Chyba(f'git sa nedá spustiť ({e})') from None
    if p.returncode not in ok:
        raise Chyba(f'git {" ".join(args[:2])} skončil kódom {p.returncode}: '
                    f'{p.stderr.decode("utf-8", "replace").strip()[:500]}')
    return p


def git_text(repo, *args, **kw):
    return git(repo, *args, **kw).stdout.decode('utf-8').strip()


def subor_z_commitu(repo, commit, cesta):
    """Bajty súboru v commite, alebo None, keď tam nie je (commit musí existovať, overí ho volajúci)."""
    p = git(repo, 'cat-file', 'blob', f'{commit}:{cesta}', ok=(0, 128))
    return p.stdout if p.returncode == 0 else None


def bloby(repo, shas):
    """Obsah blobov jedným volaním git cat-file --batch."""
    if not shas:
        return {}
    vystup = git(repo, 'cat-file', '--batch', vstup=''.join(f'{s}\n' for s in shas).encode('ascii')).stdout
    vysledok, i = {}, 0
    for s in shas:
        koniec = vystup.index(b'\n', i)
        hlavicka = vystup[i:koniec].decode('ascii', 'replace').split()
        if len(hlavicka) != 3 or hlavicka[1] != 'blob':
            raise Chyba(f'git cat-file: objekt {s} chýba alebo nie je súbor')
        n = int(hlavicka[2])
        vysledok[s] = vystup[koniec + 1:koniec + 1 + n]
        i = koniec + 1 + n + 1
    return vysledok


def nacitaj_stav(data):
    try:
        d = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise Chyba(f'{STAV} je poškodený (nie je JSON)') from None
    if (not isinstance(d, dict) or d.get('verzia') != 1 or not HEX40.fullmatch(str(d.get('kod', '')))
            or not isinstance(d.get('subory'), dict) or not d['subory']):
        raise Chyba(f'{STAV} nemá verziu 1, kod a subory')
    for k, v in d['subory'].items():
        if not bezpecna(k) or not isinstance(v, str):
            raise Chyba(f'{STAV}: nebezpečné meno alebo odtlačok {k!r}')
    if not isinstance(d.get('ostali_na_serveri', []), list):
        raise Chyba(f'{STAV}: ostali_na_serveri nie je zoznam')
    return d


def commity_od_kodu(repo, kod, head):
    """Commity kod..head. Vráti (cesty obsahu, ktoré zmenil automat, commity mimo obsahu, ktoré menia web). Commit
    automatu mimo obsah/, zlúčenie, prepísaná história alebo ručná zmena súboru, ktorý zmenil aj automat, zastaví beh."""
    if kod == head:
        return set(), []
    if git(repo, 'merge-base', '--is-ancestor', kod, head, ok=(0, 1)).returncode != 0:
        raise Zastavene(f'schválený commit kódu {kod[:7]} nie je predkom {head[:7]} (prepísaná história?); rozhodne Fable')
    obsah, rucne, caka = set(), {}, []
    for riadok in git_text(repo, 'rev-list', '--reverse', '--parents', f'{kod}..{head}').splitlines():
        commit, *rodicia = riadok.split()
        if len(rodicia) != 1:
            raise Zastavene(f'commit {commit[:7]} je zlúčenie; nahrá ho len ručný beh s --kod head po súhlase')
        autor, _, predmet = git_text(repo, 'show', '-s', '--format=%an%x00%s', commit).partition('\x00')
        cesty = [c for c in git(repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', '--no-renames', '-z',
                                commit).stdout.decode('utf-8').split('\x00') if c]
        if autor == BOT_MENO and predmet.startswith(SPRAVA_OBSAHU):
            mimo = [c for c in cesty if not c.startswith('obsah/')]
            if mimo:
                raise Zastavene(f'commit automatu {commit[:7]} mení aj súbory mimo obsah/ ({", ".join(mimo[:3])}); '
                                f'rozhodne Fable')
            obsah.update(cesty)
        elif cesty and all(c.startswith('.github/ftp/') for c in cesty):
            continue  # stav nahratia a brzda: výstup webu nemenia
        else:
            for c in cesty:
                rucne.setdefault(c, []).append(commit)
            if any(not c.startswith(BEZ_VPLYVU) for c in cesty):
                caka.append(commit)
    konflikt = sorted(obsah & set(rucne))
    if konflikt:
        raise Zastavene(f'súbory obsahu zmenil automat aj ručný commit ({", ".join(konflikt[:5])}); nahrá ich len ručný '
                        f'beh s --kod head po súhlase')
    return obsah, caka


def rozbal_kod(repo, kod, ciel):
    """Strom commitu kod do ciel (git archive bez prevodu koncov riadkov, rovnaké bajty na PC aj v Actions)."""
    p = subprocess.Popen(['git', '-c', 'core.autocrlf=false', 'archive', '--format=tar', kod], cwd=str(repo),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=p.stdout, mode='r|') as t:
            t.extractall(ciel, filter='data')
    except tarfile.TarError as e:
        p.kill()
        p.wait()
        raise Chyba(f'git archive {kod[:7]} sa nedá rozbaliť ({e})') from None
    finally:
        p.stdout.close()
    chyba = p.stderr.read().decode('utf-8', 'replace')
    p.stderr.close()
    if p.wait() != 0:
        raise Chyba(f'git archive {kod[:7]} skončil chybou: {chyba.strip()[:300]}')


def prekry_obsah(repo, head, cesty, ciel):
    """Súbory obsahu, ktoré zmenil automat, z HEAD do ciel; súbor, ktorý v HEAD už nie je, z ciel odoberie."""
    for c in cesty:
        if not c.startswith('obsah/') or not bezpecna(c):
            raise Zastavene(f'nebezpečné meno v obsahu: {c!r}')
    if not cesty:
        return 0, 0
    strom = {}
    for zaznam in git(repo, 'ls-tree', '-r', '-z', '--full-tree', head, '--', 'obsah').stdout.decode('utf-8').split('\x00'):
        if zaznam:
            meta, _, cesta = zaznam.partition('\t')
            _, typ, sha = meta.split()
            if typ == 'blob':
                strom[cesta] = sha
    zapisat = sorted(c for c in cesty if c in strom)
    data = bloby(repo, [strom[c] for c in zapisat])
    for c in zapisat:
        p = ciel / c
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data[strom[c]])
    odobrate = 0
    for c in sorted(set(cesty) - set(zapisat)):
        if (ciel / c).is_file():
            (ciel / c).unlink()
            odobrate += 1
    return len(zapisat), odobrate


def zostav(zdroj, web):
    """build.py --hosting apache z rozbaleného kódu; vráti zoznam zostavy {cesta: odtlačok}. Premenné FTP_* sa do
    zostavy neposielajú (heslo nikdy nevidí build ani obsah)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('FTP_')}
    # v GitHub Actions bez BMB_OSTRY=ano build.py stavia náhľad a hosting apache odmietne; na PC premenná nevadí
    env.update({'BMB_OSTRY': 'ano', 'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'})
    env.pop('BMB_HOSTING', None)
    p = subprocess.run([sys.executable, '-B', str(zdroj / 'build.py'), '--hosting', 'apache', '--vystup', str(web)],
                       cwd=str(zdroj), env=env, capture_output=True, encoding='utf-8', errors='replace')
    for riadok in (p.stdout + p.stderr).splitlines():
        if riadok.strip() and not riadok.startswith('commit: '):  # rozbalený kód nemá .git, commit píše plán
            print('  build.py: ' + riadok)
    if p.returncode != 0:
        raise Chyba(f'build.py skončil kódom {p.returncode} (nič sa nenahrá, na webe ostáva posledná verzia)')
    manifest = web.parent / (web.name + '.zostava.json')
    try:
        subory = citaj_json(manifest)['subory']
    except (OSError, ValueError, KeyError, TypeError):
        raise Chyba(f'zoznam zostavy {manifest} chýba alebo je poškodený') from None
    if not isinstance(subory, dict) or not subory:
        raise Chyba('zostava je prázdna')
    return subory


# --- plán ------------------------------------------------------------------------------------------------------------

def poradie(rel):
    """Najprv súbory, ktoré nie sú HTML (fotky, písma, OG), potom HTML od najhlbších, nakoniec koreň v poradí NA_KONIEC
    (.htaccess posledný). Stránka tak príde až po fotkách, na ktoré odkazuje."""
    mnozina = set(rel)
    ostatne = [r for r in mnozina if r not in NA_KONIEC]
    ne_html = sorted(r for r in ostatne if not r.endswith('.html'))
    html = sorted((r for r in ostatne if r.endswith('.html')), key=lambda r: (-r.count('/'), r))
    return ne_html + html + [r for r in NA_KONIEC if r in mnozina]


def priecinky_suborov(subory):
    vysledok = set()
    for r in subory:
        d = posixpath.dirname(r)
        while d:
            vysledok.add(d)
            d = posixpath.dirname(d)
    return sorted(vysledok)


def urob_plan(stav, zostava, web, auto):
    stare = stav['subory']
    for rel, odt in zostava.items():
        if not bezpecna(rel) or not isinstance(odt, str):
            raise Zastavene(f'nebezpečné meno v zostave: {rel!r}')
        if not (web / rel).is_file():
            raise Chyba(f'zostava nemá súbor zo svojho zoznamu: {rel}')
    nove = sorted(set(zostava) - set(stare))
    zmenene = sorted(r for r in zostava if r in stare and zostava[r] != stare[r])
    zmiznute = sorted(set(stare) - set(zostava))
    joomla = [r for r in nove if r.split('/', 1)[0] in JOOMLA]
    if joomla:
        raise Zastavene(f'zostava by zapísala na miesto Joomly ({", ".join(joomla[:5])}); rozhodne Fable')
    nahrat = poradie(nove + zmenene)
    velkosti = {r: (web / r).stat().st_size for r in nahrat}
    plan = {'nahrat': nahrat, 'nove': len(nove), 'zmenene': len(zmenene), 'zmiznute': zmiznute,
            'bajtov': sum(velkosti.values()), 'velkosti': velkosti, 'zostava': dict(sorted(zostava.items())),
            'priecinky_na_serveri': priecinky_suborov(stare), 'limit': ''}
    if auto:
        if len(nahrat) > MAX_AUTO_SUBOROV or plan['bajtov'] > MAX_AUTO_BAJTOV:
            plan['limit'] = (f'nahrať by sa malo {len(nahrat)} súborov ({plan["bajtov"]} B), automat nahrá najviac '
                             f'{MAX_AUTO_SUBOROV} a {MAX_AUTO_BAJTOV} B; skontroluje a ručne spustí Fable')
        elif len(zmiznute) > MAX_AUTO_ZMIZNUTYCH:
            plan['limit'] = (f'v zostave chýba {len(zmiznute)} súborov naposledy nahratého webu (automat najviac '
                             f'{MAX_AUTO_ZMIZNUTYCH}); skontroluje Fable')
    return plan


def rozhodni(rezim, pocet, brzda, zmena_stavu, limit):
    """Čo nasleduje po príprave: nahraj (nie, sucho, ostro), kontrola naživo a uloz (ano, nie)."""
    if rezim == 'bez-prihlasenia':
        return {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'nie'}
    if rezim == 'sucho':
        return {'nahraj': 'sucho', 'kontrola': 'nie', 'uloz': 'nie'}
    if rezim == 'ostro':
        return {'nahraj': 'ostro', 'kontrola': 'ano', 'uloz': 'ano'}
    if pocet == 0:
        return {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'ano' if zmena_stavu else 'nie'}
    if brzda:
        raise Zastavene(f'brzda {BRZDA}: posledné prihlásenie na FTP zlyhalo; {pocet} súborov čaká. Po oprave hesla '
                        f'ručný beh: gh workflow run obsah.yml -R AndryRoby/bmbuilding -f ftp=ostro')
    if limit:
        raise Zastavene(limit)
    return {'nahraj': 'ostro', 'kontrola': 'ano', 'uloz': 'ano'}


def vypis_plan(plan, stav):
    n = len(plan['nahrat'])
    riadky = [
        f'BM Building, nahratie na bmbuilding.sk: režim {plan["rezim"]}, kód {plan["kod_volba"]}',
        f'kód {plan["kod"][:7]}, obsah {plan["head"][:7]}, súborov obsahu od automatu {plan["obsah_cesty"]}; '
        f'naposledy nahraté {stav.get("nahrate", "?")} (obsah {str(stav.get("obsah", ""))[:7]})',
        f'zostava {len(plan["zostava"])} súborov; nahrať {n} (nové {plan["nove"]}, zmenené {plan["zmenene"]}, '
        f'{plan["bajtov"]} B); v zostave už nie je {len(plan["zmiznute"])} (na serveri ostávajú, nič sa nemaže)']
    if plan['caka_na_suhlas']:
        riadky.append(f'mimo obsahu čaká na Andrejov súhlas {len(plan["caka_na_suhlas"])} commitov, ktoré menia web '
                      f'(na doménu ich nahrá len ručný beh s --kod head): '
                      + ', '.join(c[:7] for c in plan['caka_na_suhlas'][:10]))
    if plan['brzda']:
        riadky.append(f'brzda {BRZDA} je zapnutá (posledné prihlásenie zlyhalo)')
    if plan['limit']:
        riadky.append('limit režimu auto: ' + plan['limit'])
    print('\n'.join(riadky))
    for rel in plan['nahrat']:
        print(f'  nahrať /{rel} ({plan["velkosti"][rel]} B)')
    for rel in plan['zmiznute']:
        print(f'  ostáva na serveri, v zostave nie je: /{rel}')
    md = ['### BM Building: nahratie na bmbuilding.sk', ''] + [f'- {r}' for r in riadky]
    if plan['nahrat']:
        md += ['', '| súbor | B |', '|---|---|'] + [f'| /{r} | {plan["velkosti"][r]} |' for r in plan['nahrat'][:100]]
        if n > 100:
            md.append(f'| … a ďalších {n - 100} | |')
    suhrn('\n'.join(md))


def priprav(repo, pracovny, rezim='auto', kod_volba='schvaleny', commit='HEAD', limity=None):
    if rezim not in REZIMY or kod_volba not in KODY:
        raise Chyba(f'neznámy režim {rezim!r} alebo kód {kod_volba!r}')
    head = git_text(repo, 'rev-parse', '--verify', f'{commit}^{{commit}}')
    data = subor_z_commitu(repo, head, STAV)
    if data is None:
        raise Chyba(f'v {head[:7]} chýba {STAV} (stav naposledy nahratého webu)')
    stav = nacitaj_stav(data)
    brzda = subor_z_commitu(repo, head, BRZDA) is not None
    if kod_volba == 'head':
        kod, obsah_cesty, caka = head, set(), []
    else:
        kod = stav['kod']
        obsah_cesty, caka = commity_od_kodu(repo, kod, head)
    strom = git_text(repo, 'rev-parse', '--verify', f'{head}:obsah')
    pracovny = Path(pracovny)
    pracovny.mkdir(parents=True, exist_ok=True)
    zdroj, web = pracovny / 'zdroj', pracovny / 'web-ftp'
    for p in (zdroj, web, pracovny / 'plan.json', pracovny / 'nahrate.json'):
        if p.exists():
            raise Chyba(f'pracovný priečinok {pracovny} nie je prázdny ({p.name}); zvoľ nový')
    zdroj.mkdir()
    rozbal_kod(repo, kod, zdroj)
    prekry_obsah(repo, head, obsah_cesty, zdroj)
    zostava = zostav(zdroj, web)
    plan = urob_plan(stav, zostava, web, (rezim == 'auto') if limity is None else limity)
    plan.update({'verzia': 1, 'rezim': rezim, 'kod_volba': kod_volba, 'head': head, 'kod': kod, 'obsah_strom': strom,
                 'stav_sha': hashlib.sha256(data).hexdigest(), 'brzda': brzda, 'caka_na_suhlas': caka,
                 'obsah_cesty': len(obsah_cesty), 'pripravene': teraz()})
    vypis_plan(plan, stav)
    zmena_stavu = stav.get('obsah_strom') != strom or stav['kod'] != kod
    try:
        plan['rozhodnutie'] = rozhodni(rezim, len(plan['nahrat']), brzda, zmena_stavu, plan['limit'])
    except Zastavene:
        plan['rozhodnutie'] = {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'nie'}
        raise
    finally:
        if 'rozhodnutie' in plan:
            (pracovny / 'plan.json').write_bytes(json_bajty(plan))
            vystup_actions(pocet=len(plan['nahrat']), **plan['rozhodnutie'])
    return plan


# --- FTP ---------------------------------------------------------------------------------------------------------------

class FtpTls(ftplib.FTP_TLS):
    """FTP s explicitným TLS a dátovým spojením v tej istej relácii TLS ako riadiace spojenie. Server WebHouse je vsftpd
    (odpoveď 234 Proceed with negotiation, FEAT bez MLSD, sonda 28. 11. 2026) s predvoleným require_ssl_reuse: dátové
    spojenie bez obnovenej relácie odmietne, štandardný ftplib reláciu neobnovuje."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


def kontext_tls():
    ctx = ssl.create_default_context()  # overí certifikát (*.webhouse.sk, DigiCert) aj meno hostiteľa
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # obnovenie relácie na dátovom spojení je s TLS 1.3 v Pythone nespoľahlivé (lístok príde po handshake); server
    # dnes vyjedná TLS 1.2 (ECDHE-RSA-AES256-GCM-SHA384)
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _zavri(f):
    try:
        f.close()
    except OSError:
        pass


class Spojenie:
    """Jedno prihlásenie na FTP. Pri prechodnej chybe pri súbore sa pripojí znova (najviac 3-krát za beh) a súbor
    nahrá ešte raz; zlé heslo (530) sa neopakuje nikdy. Údaje prihlásenia sa nikde nevypisujú."""
    PRECHODNE = (OSError, EOFError, ftplib.error_temp, ftplib.error_reply)

    def __init__(self, pouzivatel, heslo, tovaren=FtpTls, hostitel=HOSTITEL, pauza=5.0, priecinky=()):
        self._pouzivatel, self._heslo = pouzivatel, heslo
        self.tovaren, self.hostitel, self.pauza = tovaren, hostitel, pauza
        self.f = None
        self.obnovy = 0
        self.priecinky = set(priecinky)

    def __repr__(self):
        return f'Spojenie({self.hostitel})'

    def otvor(self):
        f = self.tovaren(context=kontext_tls(), timeout=60)
        try:
            f.connect(self.hostitel, PORT)
            f.auth()
        except (OSError, EOFError, ftplib.Error) as e:
            _zavri(f)
            raise Chyba(f'spojenie s {self.hostitel}:{PORT} a TLS zlyhalo ({e.__class__.__name__}: {e})') from None
        try:
            f.login(self._pouzivatel, self._heslo)
        except ftplib.error_perm as e:
            _zavri(f)
            if str(e).startswith('530'):
                raise ZleHeslo('server odmietol prihlásenie (530); ďalší pokus nerobím, aby WebHouse nezablokoval '
                               'adresu') from None
            raise Chyba(f'prihlásenie zlyhalo ({str(e)[:200]})') from None
        except (OSError, EOFError, ftplib.Error) as e:
            _zavri(f)
            raise Chyba(f'prihlásenie zlyhalo ({e.__class__.__name__}: {e})') from None
        try:
            f.prot_p()
            f.voidcmd('TYPE I')
        except (OSError, EOFError, ftplib.Error) as e:
            _zavri(f)
            raise Chyba(f'šifrovanie dátového spojenia (PROT P) zlyhalo ({e.__class__.__name__}: {e})') from None
        self.f = f
        return f

    def zatvor(self):
        if self.f is not None:
            try:
                self.f.quit()
            except (OSError, EOFError, ftplib.Error):
                _zavri(self.f)
            self.f = None

    def _priecinok(self, rel_dir):
        if not rel_dir:
            return
        casti = rel_dir.split('/')
        for i in range(1, len(casti) + 1):
            d = '/'.join(casti[:i])
            if d in self.priecinky:
                continue
            try:
                self.f.mkd(f'{KOREN_FTP}/{d}')
                print(f'  nový priečinok /{d}/')
            except ftplib.error_perm as e:
                if not str(e).startswith('550'):
                    raise
                # vsftpd vracia 550 aj pre priečinok, ktorý už je; CWD rozhodne (iný problém skončí chybou)
                self.f.cwd(f'{KOREN_FTP}/{d}')
                self.f.cwd('/')
            self.priecinky.add(d)

    def nahraj_subor(self, rel, cesta):
        velkost = cesta.stat().st_size
        for pokus in (1, 2):
            try:
                self._priecinok(posixpath.dirname(rel))
                with open(cesta, 'rb') as fh:
                    self.f.storbinary(f'STOR {KOREN_FTP}/{rel}', fh, blocksize=64 * 1024)
                na_serveri = self.f.size(f'{KOREN_FTP}/{rel}')
            except ftplib.error_perm as e:
                raise Chyba(f'/{rel}: server odmietol ({str(e)[:200]})') from None
            except self.PRECHODNE as e:
                if pokus == 2 or self.obnovy >= 3:
                    raise Chyba(f'/{rel}: spojenie zlyhalo ({e.__class__.__name__}: {e})') from None
                self.obnovy += 1
                print(f'  /{rel}: spojenie zlyhalo ({e.__class__.__name__}), pripájam sa znova ({self.obnovy}. raz)')
                self.zatvor()
                time.sleep(self.pauza)
                self.otvor()
                continue
            if na_serveri != velkost:
                raise Chyba(f'/{rel}: na serveri {na_serveri} B, lokálne {velkost} B')
            return


def over_server(f, plan, web):
    """Pred nahrávaním: koreň webu je ten s novým webom a kľúčové súbory majú na serveri veľkosť posledného nahratia.
    Výpis koreňa ide dátovým spojením, takže overí aj TLS s obnovením relácie, ktoré potrebuje nahrávanie."""
    try:
        mena = {posixpath.basename(m.rstrip('/')) for m in f.nlst(KOREN_FTP)}
    except ftplib.error_perm as e:
        raise Zastavene(f'výpis {KOREN_FTP} zlyhal ({str(e)[:120]}); nič nenahrávam') from None
    if not {'index.html', 'realizacie'} <= mena:
        raise Zastavene(f'v {KOREN_FTP} nie je index.html a realizacie/ nového webu; nič nenahrávam')
    print(f'výpis {KOREN_FTP}: {len(mena)} položiek, index.html aj realizacie/ sú (dátové spojenie TLS funguje)')
    nahrat = set(plan['nahrat'])
    for rel in ('index.html', '.htaccess', 'robots.txt', 'sitemap.xml'):
        try:
            na_serveri = f.size(f'{KOREN_FTP}/{rel}')
        except ftplib.error_perm:
            na_serveri = None
        lokalne = (web / rel).stat().st_size
        if rel in nahrat:
            print(f'  /{rel}: na serveri {na_serveri} B, nahrá sa nová verzia ({lokalne} B)')
        elif na_serveri != lokalne:
            raise Zastavene(f'/{rel}: na serveri {na_serveri} B, posledná nahratá verzia má {lokalne} B; server '
                            f'nezodpovedá {STAV} (nahral niekto iný?), nič nenahrávam')
        else:
            print(f'  /{rel}: {na_serveri} B, zhodné so stavom')


def adresa(rel):
    if rel == 'index.html':
        return DOMENA + '/'
    if rel.endswith('/index.html'):
        return f'{DOMENA}/{urllib.parse.quote(rel[:-len("index.html")])}'
    return f'{DOMENA}/{urllib.parse.quote(rel)}'


def http_ziadost(url, metoda):
    p = urllib.parse.urlsplit(url)
    spojenie = http.client.HTTPSConnection(p.hostname, p.port or 443, timeout=30, context=ssl.create_default_context())
    try:
        spojenie.request(metoda, (p.path or '/') + (f'?{p.query}' if p.query else ''),
                         headers={'User-Agent': 'Mozilla/5.0 (kontrola nahratia webu)', 'Accept-Encoding': 'identity'})
        r = spojenie.getresponse()
        telo = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, telo
    finally:
        spojenie.close()


def over_nazivo(nahrate, web, ziadost=http_ziadost, pauza=0.05):
    """Každý nahratý verejný súbor naživo: HTML bajt po bajte (GET), ostatné veľkosťou (HEAD). .htaccess nie je verejný,
    overí ho kontrola spustenia."""
    verejne = [r for r in nahrate if r != '.htaccess']
    chyby = []
    for rel in verejne:
        lokalne = (web / rel).read_bytes()
        metoda = 'GET' if rel.endswith('.html') else 'HEAD'
        s, h, telo = 0, {}, b''
        for pokus in (1, 2):
            try:
                s, h, telo = ziadost(adresa(rel), metoda)
                break
            except (OSError, http.client.HTTPException) as e:
                s, h, telo = 0, {}, f'{e.__class__.__name__}: {e}'.encode('utf-8')
                if pokus == 1:
                    time.sleep(2)
        ok = (s == 200 and telo == lokalne) if metoda == 'GET' else (
            s == 200 and h.get('content-length') == str(len(lokalne)))
        if not ok:
            chyby.append(f'/{rel}: HTTP {s}, {h.get("content-length", len(telo))} B (lokálne {len(lokalne)} B)')
        if pauza:
            time.sleep(pauza)
    print(f'naživo: {len(verejne) - len(chyby)} z {len(verejne)} nahratých verejných súborov zhodných na {DOMENA}')
    if chyby:
        raise Chyba('nahraté súbory sa na webe nezhodujú: ' + '; '.join(chyby[:10]))


def zapis_brzdu(repo, dovod):
    d = {'verzia': 1, 'od': teraz(), 'dovod': dovod, 'beh': beh_url(),
         'co_robit': 'Andrej overí heslo a uloží ho znova (gh secret set FTP_HESLO -R AndryRoby/bmbuilding), Fable '
                     'potom spustí gh workflow run obsah.yml -R AndryRoby/bmbuilding -f ftp=ostro; úspešný beh '
                     'brzdu odstráni.'}
    try:
        commit_stavu(repo, {BRZDA: json_bajty(d)}, 'ftp: brzda, prihlásenie na FTP zlyhalo [skip ci]')
        print(f'brzda zapísaná do {BRZDA}: automatické behy sa neprihlásia, kým ju neodstráni úspešný ručný beh')
    except Chyba as e:
        print(f'brzdu sa nepodarilo zapísať ({e})', file=sys.stderr)


def nahraj(pracovny, heslo_z_okna=False, tovaren=FtpTls, ziadost=http_ziadost, repo=KOREN, pauza=5.0):
    pracovny = Path(pracovny)
    plan = citaj_json(pracovny / 'plan.json')
    rezim = plan['rozhodnutie']['nahraj']
    if rezim not in ('sucho', 'ostro'):
        raise Chyba('plán nehovorí nahrávať (rozhodnutie nahraj: nie)')
    web = pracovny / 'web-ftp'
    for rel in plan['nahrat']:
        if not bezpecna(rel) or (web / rel).stat().st_size != plan['velkosti'][rel]:
            raise Chyba(f'/{rel}: súbor sa od prípravy zmenil, nič nenahrávam')
    pouzivatel = os.environ.get('FTP_POUZIVATEL', '').strip()
    heslo = os.environ.get('FTP_HESLO', '')
    if not heslo and heslo_z_okna:
        heslo = getpass.getpass('Heslo k FTP (z Majovej správy), potom Enter: ')
    if not pouzivatel or not heslo:
        raise Zastavene('chýba FTP_POUZIVATEL alebo FTP_HESLO (GitHub Secrets repozitára bmbuilding; heslo uloží Andrej '
                        'príkazom gh secret set FTP_HESLO -R AndryRoby/bmbuilding)')
    s = Spojenie(pouzivatel, heslo, tovaren=tovaren, pauza=pauza, priecinky=plan['priecinky_na_serveri'])
    heslo = None
    nahrate = []
    try:
        try:
            s.otvor()
        except ZleHeslo as e:
            if plan['rezim'] == 'auto' and repo is not None:
                zapis_brzdu(repo, str(e))
            raise
        print(f'prihlásený na {HOSTITEL} (FTP s explicitným TLS 1.2, certifikát overený)')
        over_server(s.f, plan, web)
        if rezim == 'sucho':
            print(f'suchý beh: nič som nenahral; ostrý beh by nahral {len(plan["nahrat"])} súborov')
        else:
            for i, rel in enumerate(plan['nahrat'], 1):
                s.nahraj_subor(rel, web / rel)
                nahrate.append(rel)
                print(f'  [{i}/{len(plan["nahrat"])}] nahraté /{rel} ({plan["velkosti"][rel]} B, SIZE zhodná)')
    except Chyba:
        if nahrate:
            (pracovny / 'nahrate.json').write_bytes(json_bajty({'rezim': rezim, 'ok': False, 'nahrate': nahrate,
                                                                'plan_head': plan['head'], 'cas': teraz()}))
            print(f'nahratých pred chybou: {len(nahrate)} z {len(plan["nahrat"])} (ďalší beh nahrá rozdiel znova)')
        raise
    finally:
        s.zatvor()
    if nahrate:
        over_nazivo(nahrate, web, ziadost=ziadost)
    (pracovny / 'nahrate.json').write_bytes(json_bajty({'rezim': rezim, 'ok': True, 'nahrate': nahrate,
                                                        'plan_head': plan['head'], 'cas': teraz()}))
    suhrn(f'- FTP: {"suchý beh, nič nenahraté" if rezim == "sucho" else f"nahraté {len(nahrate)} súborov"}')
    return nahrate


# --- stav --------------------------------------------------------------------------------------------------------------

def commit_stavu(repo, zmeny, sprava, zaklad=None, vetva='main', pokusy=3):
    """Commit len so súbormi zmeny ({cesta: bajty alebo None na odobratie}) nad aktuálnym origin/vetva cez dočasný
    index a push; pracovný strom ani lokálna vetva sa nemenia. zaklad: sha256 stavu, z ktorého plán vyšiel; keď sa
    stav v main medzitým zmenil (iný beh), nič neprepíše."""
    env_commit = dict(os.environ)
    if v_actions():
        env_commit.update({'GIT_AUTHOR_NAME': BOT_MENO, 'GIT_AUTHOR_EMAIL': BOT_EMAIL,
                           'GIT_COMMITTER_NAME': BOT_MENO, 'GIT_COMMITTER_EMAIL': BOT_EMAIL})
    for pokus in range(1, pokusy + 1):
        git(repo, 'fetch', '--quiet', 'origin', vetva)
        rodic = git_text(repo, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
        if zaklad is not None:
            sucasny = subor_z_commitu(repo, rodic, STAV) or b''
            if hashlib.sha256(sucasny).hexdigest() != zaklad:
                raise Zastavene(f'{STAV} sa v {vetva} medzitým zmenil (nahrával iný beh); neprepisujem ho, ďalší beh '
                                f'porovná znova')
        with tempfile.TemporaryDirectory(prefix='bmb-ftp-index-') as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, 'index'))
            git(repo, 'read-tree', rodic, env=env)
            for cesta, data in sorted(zmeny.items()):
                if data is None:
                    git(repo, 'update-index', '--force-remove', '--', cesta, env=env)
                else:
                    blob = git_text(repo, 'hash-object', '-w', '--stdin', vstup=data)
                    git(repo, 'update-index', '--add', '--cacheinfo', f'100644,{blob},{cesta}', env=env)
            strom = git_text(repo, 'write-tree', env=env)
        if strom == git_text(repo, 'rev-parse', '--verify', f'{rodic}^{{tree}}'):
            print(f'{vetva} už má tento stav, commit netreba')
            return None
        novy = git_text(repo, 'commit-tree', strom, '-p', rodic, vstup=sprava.encode('utf-8'), env=env_commit)
        if git(repo, 'push', '--quiet', 'origin', f'{novy}:refs/heads/{vetva}', ok=(0, 1)).returncode == 0:
            print(f'stav uložený: commit {novy[:7]} v {vetva}')
            return novy
        print(f'push stavu odmietnutý ({pokus}. pokus), skúšam znova nad novším {vetva}')
        time.sleep(3)
    raise Chyba(f'push stavu do {vetva} zlyhal {pokusy}-krát (ďalší beh porovná znova)')


def uloz(pracovny, repo=KOREN):
    pracovny = Path(pracovny)
    plan = citaj_json(pracovny / 'plan.json')
    if plan['rozhodnutie'].get('uloz') != 'ano':
        raise Chyba('plán stav neukladá (rozhodnutie uloz: nie)')
    nahrate = citaj_json(pracovny / 'nahrate.json') if (pracovny / 'nahrate.json').is_file() else None
    if plan['rozhodnutie']['nahraj'] == 'ostro' or plan['nahrat']:
        if not (nahrate and nahrate.get('ok') is True and nahrate.get('rezim') == 'ostro'
                and nahrate.get('nahrate') == plan['nahrat'] and nahrate.get('plan_head') == plan['head']):
            raise Chyba('nahratie neprebehlo celé; stav neukladám (ďalší beh nahrá rozdiel znova)')
    data = subor_z_commitu(repo, plan['head'], STAV)
    if data is None or hashlib.sha256(data).hexdigest() != plan['stav_sha']:
        raise Chyba(f'{STAV} v {plan["head"][:7]} nie je ten, z ktorého vyšiel plán')
    stary = nacitaj_stav(data)
    novy = dict(stary)
    # bez nahratých a zmiznutých súborov a bez zmeny stromu obsahu či kódu ostáva stav bajt po bajte rovnaký (žiadny
    # commit); inak zapíše zostavu, ktorá je teraz na serveri, a strom obsahu, z ktorého vznikla
    if (plan['nahrat'] or plan['zmiznute'] or stary.get('obsah_strom') != plan['obsah_strom']
            or stary['kod'] != plan['kod']):
        novy.update({'kod': plan['kod'], 'obsah': plan['head'], 'obsah_strom': plan['obsah_strom'],
                     'subory': plan['zostava'],
                     'ostali_na_serveri': sorted((set(stary.get('ostali_na_serveri', [])) | set(plan['zmiznute']))
                                                 - set(plan['zostava']))})
    if plan['nahrat']:
        novy.update({'nahrate': nahrate['cas'], 'kto': 'github-actions' if v_actions() else 'pc', 'beh': beh_url(),
                     'nahratych_naposledy': len(plan['nahrat'])})
        sprava = (f'ftp: nahraté na bmbuilding.sk, {len(plan["nahrat"])} súborov (kód {plan["kod"][:7]}, obsah '
                  f'{plan["head"][:7]}) [skip ci]')
    else:
        sprava = f'ftp: stav bez zmeny súborov na bmbuilding.sk (kód {plan["kod"][:7]}, obsah {plan["head"][:7]}) [skip ci]'
    zmeny = {STAV: json_bajty(novy)}
    # brzdu (zlé heslo v Actions) odstráni len úspešný ručný beh ostro v Actions, nie nahratie z PC
    if plan['brzda'] and plan['rezim'] == 'ostro' and v_actions():
        zmeny[BRZDA] = None
    return commit_stavu(repo, zmeny, sprava, zaklad=plan['stav_sha'])


def cely(pracovny_koren=PC_PRACOVNY, repo=KOREN):
    """PC (nahraj-bmb.cmd): origin/main, príprava s limitmi automatu, heslo z okna, nahratie, kontrola naživo a stav.
    Pracovný priečinok behu sa po úspechu odstráni, pri chybe ostane na posúdenie."""
    print('BM Building: nahratie zmien na bmbuilding.sk z PC')
    git(repo, 'fetch', '--quiet', 'origin', 'main')
    head = git_text(repo, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}')
    Path(pracovny_koren).mkdir(parents=True, exist_ok=True)
    pracovny = Path(tempfile.mkdtemp(prefix='beh-', dir=str(pracovny_koren)))
    print(f'pracovný priečinok: {pracovny}')
    plan = priprav(repo, pracovny, rezim='ostro', commit=head, limity=True)
    if plan['limit']:
        raise Zastavene(plan['limit'] + '; napíš Fable')
    if not plan['nahrat']:
        print('\nNa bmbuilding.sk je všetko aktuálne, netreba nič nahrať.')
        shutil.rmtree(pracovny, ignore_errors=True)
        return 0
    nahraj(pracovny, heslo_z_okna=True, repo=None)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import kontrola_spustenia
    if kontrola_spustenia.main(['--web', str(pracovny / 'web-ftp')]) != 0:
        raise Chyba('kontrola naživo našla chyby (riadky CHYBA vyššie); stav neukladám, napíš Fable')
    uloz(pracovny, repo)
    shutil.rmtree(pracovny, ignore_errors=True)
    print('\nHOTOVO: zmeny sú na https://bmbuilding.sk/')
    return 0


def _udalost(text):
    return text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def main(argv=None):
    for prud in (sys.stdout, sys.stderr):
        try:
            prud.reconfigure(encoding='utf-8')
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description='Nahratie ostrého webu na bmbuilding.sk cez FTP s TLS, len zmenené súbory.')
    sub = ap.add_subparsers(dest='prikaz', required=True)
    p = sub.add_parser('priprav', help='zostava z gitu a plán (bez hesla)')
    p.add_argument('--pracovny', type=Path, required=True)
    p.add_argument('--rezim', choices=REZIMY, default='auto')
    p.add_argument('--kod', choices=KODY, default='schvaleny')
    p.add_argument('--commit', default='HEAD')
    p = sub.add_parser('nahraj', help='prihlásenie a nahratie podľa plánu')
    p.add_argument('--pracovny', type=Path, required=True)
    p.add_argument('--heslo-z-okna', action='store_true', help='heslo z okna (getpass), keď nie je FTP_HESLO')
    p = sub.add_parser('uloz', help='nový stav commitom do main')
    p.add_argument('--pracovny', type=Path, required=True)
    p = sub.add_parser('cely', help='PC: všetko naraz z origin/main, heslo z okna')
    p.add_argument('--pracovny', type=Path, default=PC_PRACOVNY)
    a = ap.parse_args(argv)
    try:
        if a.prikaz == 'priprav':
            priprav(KOREN, a.pracovny, a.rezim, a.kod, a.commit)
        elif a.prikaz == 'nahraj':
            nahraj(a.pracovny, heslo_z_okna=a.heslo_z_okna)
        elif a.prikaz == 'uloz':
            uloz(a.pracovny)
        else:
            return cely(a.pracovny)
    except Chyba as e:
        druh = 'ZLÉ HESLO' if isinstance(e, ZleHeslo) else 'ZASTAVENÉ' if isinstance(e, Zastavene) else 'CHYBA'
        print(f'{druh}: {e}', file=sys.stderr)
        if v_actions():
            print(f'::error title=FTP bmbuilding.sk::{_udalost(str(e))}')
        suhrn(f'- **{druh}:** {e}')
        return e.kod
    return 0


if __name__ == '__main__':
    sys.exit(main())
