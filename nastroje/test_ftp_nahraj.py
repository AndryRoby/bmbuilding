"""Testy nastroje/ftp_nahraj.py bez siete: dočasný git repozitár s falošnou zostavou (build.py z testu), falošný FTP
server v pamäti (každé mazanie, premenovanie či neznámy príkaz zlyhá testom) a falošný web pre kontrolu naživo.

  python -B -X utf8 -m pytest -q nastroje/test_ftp_nahraj.py      (alebo python -m unittest nastroje.test_ftp_nahraj)
"""
import contextlib
import ftplib
import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ftp_nahraj as fn  # noqa: E402

HESLO = 'Tajne-heslo-123'
POUZIVATEL = 'uzivatel-test'

# falošný build.py: rovnaké rozhranie ako skutočný (--hosting apache --vystup DIR, zoznam zostavy vedľa výstupu)
FALOSNY_BUILD = r'''
import hashlib, json, os, sys
from pathlib import Path
if any(k.startswith('FTP_') for k in os.environ):
    print('CHYBA: premenná FTP_* v zostave', file=sys.stderr)
    sys.exit(9)
a = sys.argv[1:]
assert a[a.index('--hosting') + 1] == 'apache'
vystup = Path(a[a.index('--vystup') + 1])
koren = Path(__file__).resolve().parent
vystup.mkdir(parents=True)
subory = {}
def zapis(rel, data):
    p = vystup / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    subory[rel] = hashlib.sha256(data).hexdigest()
sablona = (koren / 'sablona' / 'stranka.html').read_bytes()
realizacie = [json.loads(p.read_text(encoding='utf-8')) for p in sorted((koren / 'obsah' / 'realizacie').glob('*.json'))]
for d in realizacie:
    zapis(f'realizacie/{d["slug"]}/index.html', sablona + d['nazov'].encode('utf-8'))
    for i, foto in enumerate(d.get('fotky', []), 1):
        zapis(f'obrazky/{d["slug"]}/{i:02d}-480.webp', b'webp:' + (koren / foto).read_bytes())
    for rel in d.get('navyse', []):
        zapis(rel, b'navyse')
zoznam = ','.join(d['slug'] for d in realizacie).encode('utf-8')
zapis('realizacie/index.html', sablona + b' zoznam ' + zoznam)
zapis('index.html', sablona + b' uvod ' + zoznam)
zapis('404.html', sablona + b' 404')
zapis('robots.txt', b'User-agent: *\nSitemap: https://bmbuilding.sk/sitemap.xml\n')
zapis('sitemap.xml', b'<urlset>' + zoznam + b'</urlset>')
zapis('.htaccess', b'RewriteEngine On\n# ' + (koren / 'sablona' / 'mena.txt').read_bytes())
(vystup.parent / (vystup.name + '.zostava.json')).write_text(json.dumps({'verzia': 1, 'subory': subory}), encoding='utf-8')
print(f'hotovo: falošná zostava, {len(subory)} súborov')
'''

BOT = ('github-actions[bot]', '41898282+github-actions[bot]@users.noreply.github.com')
FABLE = ('AndryRoby', 'fable@example.invalid')


def realizacia(slug, nazov, fotky=(), navyse=()):
    return json.dumps({'slug': slug, 'nazov': nazov, 'fotky': list(fotky), 'navyse': list(navyse)}, ensure_ascii=False)


class Repo:
    """Dočasný repozitár s bare origin; commity s menom autora ako v ostrom repozitári."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.origin = self.tmp / 'origin.git'
        self.cesta = self.tmp / 'repo'
        self.g(self.tmp, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        self.g(self.tmp, 'init', '-q', '-b', 'main', str(self.cesta))
        self.g(self.cesta, 'remote', 'add', 'origin', str(self.origin))

    @staticmethod
    def g(cwd, *args, env=None):
        p = subprocess.run(['git', '-c', 'core.autocrlf=false', '-c', 'commit.gpgsign=false', *args], cwd=str(cwd),
                           capture_output=True, env=env)
        if p.returncode:
            raise AssertionError(f'git {args}: {p.stderr.decode("utf-8", "replace")}')
        return p.stdout.decode('utf-8').strip()

    def commit(self, subory=None, zmaz=(), autor=FABLE, sprava='fable: zmena', push=True):
        for rel, data in (subory or {}).items():
            p = self.cesta / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data.encode('utf-8') if isinstance(data, str) else data)
        for rel in zmaz:
            (self.cesta / rel).unlink()
        self.g(self.cesta, 'add', '-A')
        env = dict(os.environ, GIT_AUTHOR_NAME=autor[0], GIT_AUTHOR_EMAIL=autor[1],
                   GIT_COMMITTER_NAME=autor[0], GIT_COMMITTER_EMAIL=autor[1])
        self.g(self.cesta, 'commit', '-q', '--allow-empty', '-m', sprava, env=env)
        if push:
            self.g(self.cesta, 'push', '-q', 'origin', 'HEAD:main')
        return self.head()

    def head(self):
        return self.g(self.cesta, 'rev-parse', 'HEAD')

    def pull(self):
        self.g(self.cesta, 'pull', '-q', '--ff-only', 'origin', 'main')

    def subor_v_origin(self, rel):
        p = subprocess.run(['git', 'cat-file', 'blob', f'main:{rel}'], cwd=str(self.origin), capture_output=True)
        return p.stdout if p.returncode == 0 else None


class Server:
    """Stav falošného FTP servera: súbory {absolútna cesta: bajty}, priečinky a záznam príkazov."""

    def __init__(self, heslo=HESLO):
        self.heslo = heslo
        self.subory = {}
        self.priecinky = {'/', fn.KOREN_FTP}
        self.log = []
        self.prerus_stor = {}  # cesta -> počet prerušení pred úspechom
        self.zla_velkost = set()

    def nahraj_web(self, web):
        for p in Path(web).rglob('*'):
            rel = p.relative_to(web).as_posix()
            if p.is_file():
                self.subory[f'{fn.KOREN_FTP}/{rel}'] = p.read_bytes()
                d = os.path.dirname(rel)
                while d:
                    self.priecinky.add(f'{fn.KOREN_FTP}/{d}')
                    d = os.path.dirname(d)
        # Joomla vedľa nového webu
        self.subory[f'{fn.KOREN_FTP}/index.php'] = b'<?php joomla'
        self.subory[f'{fn.KOREN_FTP}/configuration.php'] = b'<?php heslo db'
        self.priecinky.add(f'{fn.KOREN_FTP}/administrator')

    def prikazy(self, nazov):
        return [z for z in self.log if z[0] == nazov]

    def tovaren(self):
        server = self

        class FalosneFtp:
            def __init__(self, context=None, timeout=None):
                assert isinstance(context, ssl.SSLContext)
                self._prihlaseny = False

            def connect(self, host, port):
                server.log.append(('connect', host, port))
                return '220 Welcome to WebHouse FTP service.'

            def auth(self):
                server.log.append(('auth',))
                return '234 Proceed with negotiation.'

            def login(self, user, passwd):
                server.log.append(('login', user))
                if passwd != server.heslo:
                    raise ftplib.error_perm('530 Login incorrect.')
                self._prihlaseny = True
                return '230 Login successful.'

            def prot_p(self):
                server.log.append(('prot_p',))

            def voidcmd(self, cmd):
                server.log.append(('voidcmd', cmd))
                return '200 OK'

            def nlst(self, cesta):
                assert self._prihlaseny
                server.log.append(('nlst', cesta))
                mena = {k[len(cesta) + 1:].split('/')[0] for k in list(server.subory) + list(server.priecinky)
                        if k.startswith(cesta + '/')}
                return [f'{cesta}/{m}' for m in sorted(mena) if not m.startswith('.')]

            def size(self, cesta):
                if cesta not in server.subory:
                    raise ftplib.error_perm('550 Could not get file size.')
                return len(server.subory[cesta]) + (1 if cesta in server.zla_velkost else 0)

            def mkd(self, cesta):
                server.log.append(('mkd', cesta))
                if cesta in server.priecinky:
                    raise ftplib.error_perm('550 Create directory operation failed.')
                assert os.path.dirname(cesta) in server.priecinky, cesta
                server.priecinky.add(cesta)
                return cesta

            def cwd(self, cesta):
                if cesta not in server.priecinky:
                    raise ftplib.error_perm('550 Failed to change directory.')
                return '250 OK'

            def storbinary(self, prikaz, fh, blocksize=8192):
                assert self._prihlaseny and prikaz.startswith('STOR ')
                cesta = prikaz[5:]
                if os.path.dirname(cesta) not in server.priecinky:
                    raise ftplib.error_perm('553 Could not create file.')
                if server.prerus_stor.get(cesta):
                    server.prerus_stor[cesta] -= 1
                    raise ConnectionResetError('spojenie prerušené')
                server.subory[cesta] = fh.read()
                server.log.append(('STOR', cesta))
                return '226 Transfer complete.'

            def quit(self):
                server.log.append(('quit',))

            def close(self):
                pass

            def __getattr__(self, meno):
                raise AssertionError(f'nečakané volanie FTP: {meno} (mazanie a premenovanie nikdy)')

        return FalosneFtp

    def ziadost(self, url, metoda):
        """Falošný web: Apache servíruje www_root (adresár s lomkou = index.html)."""
        cesta = url[len(fn.DOMENA):]
        rel = cesta.lstrip('/')
        if not rel or rel.endswith('/'):
            rel += 'index.html'
        data = self.subory.get(f'{fn.KOREN_FTP}/{rel}')
        if data is None:
            return 404, {}, b''
        return 200, {'content-length': str(len(data))}, (data if metoda == 'GET' else b'')


class Zaklad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='test-ftp-nahraj-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        prostredie = {k: v for k, v in os.environ.items() if not k.startswith(('FTP_', 'GITHUB_'))}
        prazdny = Path(self.tmp) / 'gitconfig'
        prazdny.write_text('', encoding='utf-8')
        prostredie.update({'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': str(prazdny),
                           'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
                           'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'})
        patch = mock.patch.dict(os.environ, prostredie, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.r = Repo(self.tmp)
        self.r.commit({'build.py': FALOSNY_BUILD, 'sablona/stranka.html': '<html>v1 ', 'sablona/mena.txt': 'realizacie',
                       'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok', ['obsah/obrazky/rd-pezinok/01.jpg']),
                       'obsah/obrazky/rd-pezinok/01.jpg': 'jpg-pezinok', 'obsah/.obsah-stav.json': '{"verzia": 2}'},
                      sprava='fable: web')
        self.kod = self.r.head()
        # stav ako po prvom nahratí: zostava commitu kod na serveri
        web = Path(self.tmp) / 'prvy' / 'web-ftp'
        zdroj = Path(self.tmp) / 'prvy' / 'zdroj'
        zdroj.mkdir(parents=True)
        with contextlib.redirect_stdout(io.StringIO()):
            fn.rozbal_kod(self.r.cesta, self.kod, zdroj)
            subory = fn.zostav(zdroj, web)
        strom = self.r.g(self.r.cesta, 'rev-parse', f'{self.kod}:obsah')
        self.stav = {'verzia': 1, 'kod': self.kod, 'obsah': self.kod, 'obsah_strom': strom, 'nahrate': '2026-11-26T22:45:00Z',
                     'kto': 'pc', 'subory': subory, 'ostali_na_serveri': []}
        self.r.commit({fn.STAV: fn.json_bajty(self.stav)}, sprava='fable: stav nahratia')
        self.server = Server()
        self.server.nahraj_web(web)
        self.cislo = 0

    def pracovny(self):
        self.cislo += 1
        return Path(self.tmp) / f'beh-{self.cislo}'

    def priprav(self, rezim='auto', kod='schvaleny', **kw):
        p = self.pracovny()
        with contextlib.redirect_stdout(io.StringIO()):
            plan = fn.priprav(self.r.cesta, p, rezim, kod, **kw)
        return p, plan

    def nahraj(self, p, heslo=HESLO, ocakavana=None):
        env = {'FTP_POUZIVATEL': POUZIVATEL, 'FTP_HESLO': heslo}
        vystup = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(vystup), contextlib.redirect_stderr(vystup):
            if ocakavana:
                with self.assertRaises(ocakavana):
                    fn.nahraj(p, tovaren=self.server.tovaren(), ziadost=self.server.ziadost, repo=self.r.cesta, pauza=0)
            else:
                fn.nahraj(p, tovaren=self.server.tovaren(), ziadost=self.server.ziadost, repo=self.r.cesta, pauza=0)
        return vystup.getvalue()

    def uloz(self, p):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn.uloz(p, repo=self.r.cesta)

    def bot_commit(self, subory=None, zmaz=()):
        return self.r.commit(subory, zmaz=zmaz, autor=BOT, sprava='obsah: aktualizácia z arling-obsah [skip ci]')

    def nova_realizacia(self):
        return self.bot_commit({'obsah/realizacie/fb-123.json': realizacia('fb-123', 'Nová stavba',
                                                                           ['obsah/obrazky/fb-123/01.jpg']),
                                'obsah/obrazky/fb-123/01.jpg': 'jpg-nova', 'obsah/.obsah-stav.json': '{"verzia": 2, "n": 1}'})


class TestPlan(Zaklad):
    def test_nezmeneny_web_0_zmien(self):
        _, plan = self.priprav('sucho')
        self.assertEqual(plan['nahrat'], [])
        self.assertEqual(plan['zmiznute'], [])
        self.assertEqual(plan['rozhodnutie'], {'nahraj': 'sucho', 'kontrola': 'nie', 'uloz': 'nie'})

    def test_auto_bez_zmeny_nic_nerobi(self):
        _, plan = self.priprav('auto')
        self.assertEqual(plan['rozhodnutie'], {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'nie'})

    def test_nova_realizacia_a_poradie(self):
        self.nova_realizacia()
        _, plan = self.priprav('auto')
        self.assertEqual(plan['nahrat'], ['obrazky/fb-123/01-480.webp', 'realizacie/fb-123/index.html',
                                          'realizacie/index.html', 'index.html', 'sitemap.xml'])
        self.assertEqual((plan['nove'], plan['zmenene']), (2, 3))
        self.assertEqual(plan['rozhodnutie'], {'nahraj': 'ostro', 'kontrola': 'ano', 'uloz': 'ano'})

    def test_poradie_htaccess_posledny(self):
        rel = ['.htaccess', 'index.html', 'kontakt/index.html', 'realizacie/a/index.html', 'robots.txt', 'og/a.jpg',
               'llms.txt', 'sitemap.xml', '404.html', 'novy.txt']
        self.assertEqual(fn.poradie(rel), ['novy.txt', 'og/a.jpg', 'realizacie/a/index.html', 'kontakt/index.html',
                                           '404.html', 'index.html', 'robots.txt', 'sitemap.xml', 'llms.txt', '.htaccess'])

    def test_dizajn_mimo_obsahu_caka_na_suhlas(self):
        dizajn = self.r.commit({'sablona/stranka.html': '<html>v2 '}, sprava='fable: nový dizajn')
        self.r.commit({'README.md': 'popis', 'nastroje/x.py': 'x = 1'}, sprava='fable: dokumentácia')
        self.nova_realizacia()
        p, plan = self.priprav('auto')
        # zostava zo schváleného kódu (v1): starej stránke sa nič nezmení, nová má starý dizajn
        self.assertNotIn('realizacie/rd-pezinok/index.html', plan['nahrat'])
        self.assertIn('realizacie/fb-123/index.html', plan['nahrat'])
        self.assertTrue((p / 'web-ftp/realizacie/fb-123/index.html').read_bytes().startswith(b'<html>v1 '))
        self.assertEqual(plan['caka_na_suhlas'], [dizajn])
        # po súhlase ručný beh s kódom HEAD nahrá aj dizajn
        _, plan = self.priprav('ostro', 'head')
        self.assertIn('realizacie/rd-pezinok/index.html', plan['nahrat'])
        self.assertEqual(plan['kod'], self.r.head())

    def test_rucna_zmena_obsahu_nejde_sama(self):
        self.r.commit({'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok upravené',
                                                                      ['obsah/obrazky/rd-pezinok/01.jpg'])},
                      sprava='fable: oprava textu')
        _, plan = self.priprav('auto')
        self.assertEqual(plan['nahrat'], [])
        self.assertEqual(len(plan['caka_na_suhlas']), 1)

    def test_konflikt_automatu_a_rucneho_commitu_zastavi(self):
        self.nova_realizacia()
        self.r.commit({'obsah/realizacie/fb-123.json': realizacia('fb-123', 'Ručne', ['obsah/obrazky/fb-123/01.jpg'])},
                      sprava='fable: ručná úprava položky z Facebooku')
        with self.assertRaises(fn.Zastavene) as k:
            self.priprav('auto')
        self.assertIn('obsah/realizacie/fb-123.json', str(k.exception))

    def test_automat_mimo_obsahu_zastavi(self):
        self.bot_commit({'build.py': FALOSNY_BUILD + '\n# zmena\n'})
        with self.assertRaises(fn.Zastavene) as k:
            self.priprav('auto')
        self.assertIn('mení aj súbory mimo obsah/ (build.py)', str(k.exception))

    def test_prekrytie_odmietne_cestu_mimo_obsahu(self):
        # druhá poistka: aj keby sa cesta mimo obsah/ dostala do zoznamu, prekrytie ju nezapíše
        with self.assertRaises(fn.Zastavene):
            fn.prekry_obsah(self.r.cesta, self.r.head(), {'build.py'}, Path(self.tmp) / 'nikam')
        with self.assertRaises(fn.Zastavene):
            fn.prekry_obsah(self.r.cesta, self.r.head(), {'obsah/../build.py'}, Path(self.tmp) / 'nikam')

    def test_zlucenie_zastavi(self):
        self.r.g(self.r.cesta, 'checkout', '-q', '-b', 'vetva')
        self.r.commit({'README.md': 'a'}, push=False)
        self.r.g(self.r.cesta, 'checkout', '-q', 'main')
        self.r.commit({'LICENCIE.md': 'b'}, push=False)
        env = dict(os.environ, GIT_AUTHOR_NAME='x', GIT_AUTHOR_EMAIL='x@x', GIT_COMMITTER_NAME='x', GIT_COMMITTER_EMAIL='x@x')
        self.r.g(self.r.cesta, 'merge', '-q', '--no-ff', '-m', 'zlúčenie', 'vetva', env=env)
        with self.assertRaises(fn.Zastavene) as k:
            self.priprav('auto')
        self.assertIn('zlúčenie', str(k.exception))

    def test_kod_mimo_historie_zastavi(self):
        stav = dict(self.stav, kod='0' * 40)
        self.r.commit({fn.STAV: fn.json_bajty(stav)})
        with self.assertRaises(fn.Chyba):
            self.priprav('auto')

    def test_zmazana_fotka_ostane_na_serveri(self):
        self.bot_commit({'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok', [])},
                        zmaz=['obsah/obrazky/rd-pezinok/01.jpg'])
        p, plan = self.priprav('auto')
        self.assertEqual(plan['zmiznute'], ['obrazky/rd-pezinok/01-480.webp'])
        self.assertEqual(plan['nahrat'], [])
        self.assertEqual(plan['rozhodnutie'], {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'ano'})
        self.uloz(p)
        self.assertIn(f'{fn.KOREN_FTP}/obrazky/rd-pezinok/01-480.webp', self.server.subory)
        stav = json.loads(self.r.subor_v_origin(fn.STAV))
        self.assertEqual(stav['ostali_na_serveri'], ['obrazky/rd-pezinok/01-480.webp'])

    def test_joomla_zastavi(self):
        self.bot_commit({'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok',
                                                                        ['obsah/obrazky/rd-pezinok/01.jpg'],
                                                                        navyse=['administrator/index.html'])})
        with self.assertRaises(fn.Zastavene) as k:
            self.priprav('ostro')
        self.assertIn('Joomly', str(k.exception))

    def test_limit_auto_zastavi_rucny_beh_nie(self):
        navyse = [f'obrazky/rd-pezinok/x{i:03d}.webp' for i in range(fn.MAX_AUTO_SUBOROV + 1)]
        self.bot_commit({'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok',
                                                                        ['obsah/obrazky/rd-pezinok/01.jpg'], navyse)})
        with self.assertRaises(fn.Zastavene) as k:
            self.priprav('auto')
        self.assertIn('automat nahrá najviac', str(k.exception))
        plan = fn.citaj_json(Path(self.tmp) / f'beh-{self.cislo}' / 'plan.json')
        self.assertEqual(plan['rozhodnutie']['nahraj'], 'nie')
        _, plan = self.priprav('ostro')
        self.assertEqual(plan['rozhodnutie']['nahraj'], 'ostro')

    def test_heslo_sa_do_zostavy_nedostane(self):
        self.nova_realizacia()
        with mock.patch.dict(os.environ, {'FTP_HESLO': HESLO, 'FTP_POUZIVATEL': POUZIVATEL}):
            _, plan = self.priprav('auto')  # falošný build.py skončí kódom 9, keby videl FTP_*
        self.assertTrue(plan['nahrat'])

    def test_pracovny_priecinok_musi_byt_prazdny(self):
        p, _ = self.priprav('sucho')
        with self.assertRaises(fn.Chyba):
            with contextlib.redirect_stdout(io.StringIO()):
                fn.priprav(self.r.cesta, p, 'sucho')


class TestBezpecneMena(unittest.TestCase):
    def test_mena(self):
        for dobre in ('.htaccess', 'index.html', 'obrazky/rd-pezinok/01-480.avif', 'aabb2851f8b3f56e64b8c49625376282.txt',
                      'fonts/geist-latin.woff2', 'obsah/.obsah-stav.json'):
            self.assertTrue(fn.bezpecna(dobre), dobre)
        for zle in ('', '.', '..', '../x', 'a/../b', 'a/./b', '/x', 'a//b', 'a\\b', 'a b', 'x\r\nDELE index.html',
                    'x\nRMD www_root', '-a', 'a/-b', 'á.html', 'a/', None, 'x' * 401):
            self.assertFalse(fn.bezpecna(zle), repr(zle))

    def test_nebezpecne_meno_v_zostave_zastavi(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'index.html').write_bytes(b'x')
            stav = {'subory': {'index.html': 'a'}}
            with self.assertRaises(fn.Zastavene):
                fn.urob_plan(stav, {'index.html': 'a', '../mimo.txt': 'b'}, Path(tmp), auto=False)


class TestNahratie(Zaklad):
    def test_sucho_sa_prihlasi_a_nic_nenahra(self):
        self.nova_realizacia()
        p, plan = self.priprav('sucho')
        vystup = self.nahraj(p)
        self.assertEqual(self.server.prikazy('STOR'), [])
        self.assertEqual(self.server.prikazy('mkd'), [])
        self.assertEqual(len(self.server.prikazy('login')), 1)
        self.assertIn('suchý beh: nič som nenahral; ostrý beh by nahral 5 súborov', vystup)
        self.assertIn('dátové spojenie TLS funguje', vystup)

    def test_ostro_nahra_v_poradi_overi_a_ulozi(self):
        self.nova_realizacia()
        p, plan = self.priprav('auto')
        self.nahraj(p)
        self.assertEqual([c for _, c in self.server.prikazy('STOR')],
                         [f'{fn.KOREN_FTP}/{r}' for r in plan['nahrat']])
        self.assertEqual([c for _, c in self.server.prikazy('mkd')],
                         [f'{fn.KOREN_FTP}/obrazky/fb-123', f'{fn.KOREN_FTP}/realizacie/fb-123'])
        web = p / 'web-ftp'
        for rel in plan['nahrat']:
            self.assertEqual(self.server.subory[f'{fn.KOREN_FTP}/{rel}'], (web / rel).read_bytes())
        # Joomla ostala nedotknutá
        self.assertEqual(self.server.subory[f'{fn.KOREN_FTP}/configuration.php'], b'<?php heslo db')
        commit = self.uloz(p)
        self.assertTrue(commit)
        stav = json.loads(self.r.subor_v_origin(fn.STAV))
        self.assertEqual(stav['subory'], plan['zostava'])
        self.assertEqual(stav['obsah'], plan['head'])
        sprava = self.r.g(self.r.origin, 'log', '-1', '--format=%s', 'main')
        self.assertTrue(sprava.startswith('ftp: nahraté na bmbuilding.sk, 5 súborov') and sprava.endswith('[skip ci]'), sprava)
        zmenene = self.r.g(self.r.origin, 'diff-tree', '--no-commit-id', '--name-only', '-r', 'main')
        self.assertEqual(zmenene, fn.STAV)
        # idempotencia: ďalší beh nad novým main nič nenahrá
        self.r.pull()
        _, plan2 = self.priprav('auto')
        self.assertEqual(plan2['nahrat'], [])
        self.assertEqual(plan2['rozhodnutie']['nahraj'], 'nie')

    def test_htaccess_posledny_aj_pri_novom_mene_v_koreni(self):
        self.r.commit({'sablona/mena.txt': 'realizacie|novinky'}, sprava='fable: nové meno v koreni')
        self.bot_commit({'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok',
                                                                        ['obsah/obrazky/rd-pezinok/01.jpg'],
                                                                        navyse=['novinky/index.html'])})
        p, plan = self.priprav('ostro', 'head')
        self.nahraj(p)
        stor = [c for _, c in self.server.prikazy('STOR')]
        self.assertEqual(stor[-1], f'{fn.KOREN_FTP}/.htaccess')
        self.assertLess(stor.index(f'{fn.KOREN_FTP}/novinky/index.html'), stor.index(f'{fn.KOREN_FTP}/.htaccess'))

    def test_zle_heslo_jeden_pokus_a_brzda_v_rezime_auto(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        vystup = self.nahraj(p, heslo='zle-heslo', ocakavana=fn.ZleHeslo)
        self.assertEqual(len(self.server.prikazy('login')), 1)
        self.assertEqual(self.server.prikazy('STOR'), [])
        self.assertNotIn('zle-heslo', vystup)
        brzda = json.loads(self.r.subor_v_origin(fn.BRZDA))
        self.assertIn('530', brzda['dovod'])
        # ďalší automatický beh sa neprihlási
        self.r.pull()
        with self.assertRaises(fn.Zastavene) as k:
            self.priprav('auto')
        self.assertIn('brzda', str(k.exception))

    def test_zle_heslo_v_rucnom_behu_bez_brzdy(self):
        self.nova_realizacia()
        p, _ = self.priprav('ostro')
        self.nahraj(p, heslo='zle-heslo', ocakavana=fn.ZleHeslo)
        self.assertIsNone(self.r.subor_v_origin(fn.BRZDA))

    def test_rucny_ostro_v_actions_odstrani_brzdu(self):
        self.r.commit({fn.BRZDA: '{"verzia": 1}'}, autor=BOT, sprava='ftp: brzda [skip ci]')
        self.nova_realizacia()
        p, plan = self.priprav('ostro')
        self.assertTrue(plan['brzda'])
        self.nahraj(p)
        with mock.patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            self.uloz(p)
        self.assertIsNone(self.r.subor_v_origin(fn.BRZDA))
        self.assertIsNotNone(self.r.subor_v_origin(fn.STAV))

    def test_heslo_sa_nikde_nevypise_ani_nezapise(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        vystup = self.nahraj(p)
        self.uloz(p)
        self.assertNotIn(HESLO, vystup)
        self.assertNotIn(POUZIVATEL, vystup)
        for subor in p.glob('*.json'):
            self.assertNotIn(HESLO, subor.read_text(encoding='utf-8'))
        self.assertNotIn(HESLO.encode(), self.r.subor_v_origin(fn.STAV))
        self.assertNotIn(HESLO, repr(fn.Spojenie(POUZIVATEL, HESLO)))

    def test_prechodna_chyba_spojenia_sa_zopakuje(self):
        self.nova_realizacia()
        p, plan = self.priprav('auto')
        self.server.prerus_stor[f'{fn.KOREN_FTP}/realizacie/fb-123/index.html'] = 1
        self.nahraj(p)
        self.assertEqual(len(self.server.prikazy('login')), 2)
        self.assertEqual(len(self.server.prikazy('STOR')), len(plan['nahrat']))
        self.uloz(p)

    def test_opakovana_chyba_spojenia_nic_neulozi(self):
        self.nova_realizacia()
        p, plan = self.priprav('auto')
        self.server.prerus_stor[f'{fn.KOREN_FTP}/realizacie/fb-123/index.html'] = 2
        self.nahraj(p, ocakavana=fn.Chyba)
        nahrate = fn.citaj_json(p / 'nahrate.json')
        self.assertIs(nahrate['ok'], False)
        self.assertEqual(nahrate['nahrate'], ['obrazky/fb-123/01-480.webp'])
        with self.assertRaises(fn.Chyba):
            self.uloz(p)
        self.assertEqual(json.loads(self.r.subor_v_origin(fn.STAV))['obsah'], self.stav['obsah'])
        # ďalší beh nahrá celý rozdiel znova (aj súbor nahratý pred chybou)
        self.r.pull()
        _, plan2 = self.priprav('auto')
        self.assertEqual(plan2['nahrat'], plan['nahrat'])

    def test_velkost_na_serveri_nesedi(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        self.server.zla_velkost.add(f'{fn.KOREN_FTP}/obrazky/fb-123/01-480.webp')
        self.nahraj(p, ocakavana=fn.Chyba)
        with self.assertRaises(fn.Chyba):
            self.uloz(p)

    def test_server_mimo_stavu_nic_nenahra(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        self.server.subory[f'{fn.KOREN_FTP}/robots.txt'] = b'nahral niekto iny'
        vystup = self.nahraj(p, ocakavana=fn.Zastavene)
        self.assertEqual(self.server.prikazy('STOR'), [])
        self.assertNotIn(HESLO, vystup)

    def test_nazivo_nezhodne_neulozi(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        povodna = self.server.ziadost
        self.server.ziadost = lambda url, metoda: (404, {}, b'') if 'fb-123' in url else povodna(url, metoda)
        self.nahraj(p, ocakavana=fn.Chyba)
        self.assertFalse((p / 'nahrate.json').is_file() and fn.citaj_json(p / 'nahrate.json').get('ok'))
        with self.assertRaises(fn.Chyba):
            self.uloz(p)

    def test_bez_udajov_prihlasenia_zastavi(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        with mock.patch.dict(os.environ, {'FTP_POUZIVATEL': POUZIVATEL, 'FTP_HESLO': ''}):
            with self.assertRaises(fn.Zastavene), contextlib.redirect_stdout(io.StringIO()):
                fn.nahraj(p, tovaren=self.server.tovaren(), ziadost=self.server.ziadost, repo=self.r.cesta, pauza=0)
        self.assertEqual(self.server.log, [])

    def test_bez_prihlasenia_nenahrava(self):
        self.nova_realizacia()
        p, plan = self.priprav('bez-prihlasenia')
        self.assertEqual(plan['rozhodnutie'], {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'nie'})
        with self.assertRaises(fn.Chyba):
            self.nahraj(p)
        self.assertEqual(self.server.log, [])

    def test_rucny_ostro_bez_zmien_sa_prihlasi_a_nezapise_nic(self):
        p, plan = self.priprav('ostro')
        self.assertEqual(plan['nahrat'], [])
        self.nahraj(p)
        self.assertEqual(len(self.server.prikazy('login')), 1)
        pred = self.r.g(self.r.origin, 'rev-parse', 'main')
        self.assertIsNone(self.uloz(p))
        self.assertEqual(self.r.g(self.r.origin, 'rev-parse', 'main'), pred)

    def test_auto_bez_suborov_ale_s_inym_stromom_ulozi_strom(self):
        self.r.commit({'obsah/realizacie/rd-pezinok.json': realizacia('rd-pezinok', 'RD Pezinok ručne',
                                                                      ['obsah/obrazky/rd-pezinok/01.jpg'])})
        p, plan = self.priprav('auto')
        self.assertEqual(plan['rozhodnutie'], {'nahraj': 'nie', 'kontrola': 'nie', 'uloz': 'ano'})
        self.uloz(p)
        stav = json.loads(self.r.subor_v_origin(fn.STAV))
        self.assertEqual(stav['obsah_strom'], plan['obsah_strom'])
        self.assertEqual(stav['nahrate'], self.stav['nahrate'])


class TestSubeh(Zaklad):
    """Dva behy z toho istého stavu (AGENTS.md bod 12a): neskôr ukladaný stav nikdy neprepíše ten, ktorý medzitým
    zapísal iný beh; skúšané v oboch poradiach."""

    def dva_plany(self):
        self.nova_realizacia()
        p1, _ = self.priprav('auto')
        p2, _ = self.priprav('auto')
        self.nahraj(p1)
        self.nahraj(p2)
        return p1, p2

    def test_prvy_potom_druhy(self):
        p1, p2 = self.dva_plany()
        self.assertTrue(self.uloz(p1))
        stav = self.r.subor_v_origin(fn.STAV)
        with self.assertRaises(fn.Zastavene):
            self.uloz(p2)
        self.assertEqual(self.r.subor_v_origin(fn.STAV), stav)

    def test_druhy_potom_prvy(self):
        p1, p2 = self.dva_plany()
        self.assertTrue(self.uloz(p2))
        stav = self.r.subor_v_origin(fn.STAV)
        with self.assertRaises(fn.Zastavene):
            self.uloz(p1)
        self.assertEqual(self.r.subor_v_origin(fn.STAV), stav)

    def test_novsi_commit_v_main_nevadi(self):
        self.nova_realizacia()
        p, _ = self.priprav('auto')
        self.nahraj(p)
        # medzitým iný push (napríklad oprava dizajnu): stav sa uloží nad ním, nič sa nestratí
        klon = Path(self.tmp) / 'klon'
        Repo.g(self.tmp, 'clone', '-q', str(self.r.origin), str(klon))
        (klon / 'README.md').write_text('iný push', encoding='utf-8')
        Repo.g(klon, 'add', '-A')
        env = dict(os.environ, GIT_AUTHOR_NAME='x', GIT_AUTHOR_EMAIL='x@x', GIT_COMMITTER_NAME='x', GIT_COMMITTER_EMAIL='x@x')
        Repo.g(klon, 'commit', '-q', '-m', 'fable: iný push', env=env)
        Repo.g(klon, 'push', '-q', 'origin', 'HEAD:main')
        self.uloz(p)
        self.assertEqual(self.r.subor_v_origin('README.md'), 'iný push'.encode('utf-8'))
        self.assertIsNotNone(self.r.subor_v_origin(fn.STAV))


class TestTls(unittest.TestCase):
    def test_kontext_overuje_certifikat_a_drzi_tls_12(self):
        ctx = fn.kontext_tls()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual((ctx.minimum_version, ctx.maximum_version), (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2))

    def test_datove_spojenie_obnovi_reláciu_tls(self):
        f = fn.FtpTls(context=mock.Mock())
        f.host = 'u14.webhouse.sk'
        f.sock = mock.Mock(session='relacia-riadiaceho-spojenia')
        f._prot_p = True
        holy = mock.Mock()
        with mock.patch.object(ftplib.FTP, 'ntransfercmd', return_value=(holy, 10)):
            conn, velkost = f.ntransfercmd('STOR /www_root/index.html')
        f.context.wrap_socket.assert_called_once_with(holy, server_hostname='u14.webhouse.sk',
                                                      session='relacia-riadiaceho-spojenia')
        self.assertIs(conn, f.context.wrap_socket.return_value)
        self.assertEqual(velkost, 10)


if __name__ == '__main__':
    unittest.main()
