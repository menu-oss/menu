# -*- coding: utf-8 -*-
"""
도입 자료 제출 → 백오피스 매장 외관 사진 자동 저장 (윈도우 PC용)
uploader.py(웰컴킷)와 같은 방식이지만 별개 프로그램이에요. uploader.py 는 건드리지 않아요.

동작
  1. 메뉴등록 Apps Script에 '외관 사진을 냈고 아직 백오피스에 안 올린' 매장이 있는지 물어봐요. 없으면 바로 끝나요.
  2. 있으면 보이지 않는 브라우저로 백오피스에 로그인해요.
  3. 매장마다: '업로드 중' 표시(잠금) → 사진 받기 → 매장 화면의 외관 사진 칸에 추가 → 저장 → 결과 기록
  4. 결과는 「메뉴등록진행현황」의 '백오피스외관' 칸과 슬랙 #03계약완료알림 매장 스레드에 남아요.

실행
  python exterior_uploader.py                 (작업 스케줄러가 5분마다 실행)
  python exterior_uploader.py --show          브라우저 화면을 보이게 실행 (처음 확인할 때)
  python exterior_uploader.py --test 매장ID   시트와 상관없이 sample.jpg 한 장을 그 매장에 올려 보기 (테스트 매장에만!)

외관 사진 칸 설정: 2026-12-09 백오피스 캡처로 확인한 값이 들어 있어요 (매장 이미지 / PUT /v2/stores/{매장식별자} / media_count, media_N).
백오피스 화면이나 저장 방식이 바뀌면 아래 설정만 다시 맞추면 돼요.
"""
import base64
import configparser
import json
import logging
import os
import re
import socket
import sys
import tempfile
import time
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKOFFICE = 'https://backoffice-production.passorder.me'
API_HOST = 'https://release.passorder.me:9999'

# ================= 외관 사진 칸 설정 (캡처 보고 채우기) =================
# 1) 매장 화면에서 외관 사진 칸 위에 보이는 라벨 글자
EXTERIOR_LABEL = '매장 이미지'
# 2) 외관 사진을 저장할 때 나가는 PUT 요청 주소 (매장 서비스 ID 자리는 {ID})
#    웰컴킷과 같으면 그대로: /v2/stores/services/{ID}
EXTERIOR_SAVE_PATH = '/v2/stores/{ID}'   # 2026-12-09 캡처: 매장 정보 주소로 저장 (웰컴킷은 /services/)
# 3) 그 요청 Payload 의 칸 이름: 사진 개수 칸, 사진 칸 앞부분 (media_count / media_1, media_2 ...)
EXTERIOR_COUNT_FIELD = 'media_count'
EXTERIOR_IMAGE_PREFIX = 'media_'
# 설정을 다 채웠으면 True 로 바꿔 주세요. False 면 실제 저장을 하지 않아요 (안전장치)
CONFIGURED = True
# ======================================================================

logging.basicConfig(
    filename=os.path.join(BASE_DIR, 'exterior_uploader.log'), level=logging.INFO, encoding='utf-8',
    format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('exterior')


def load_config():
    cfg = configparser.ConfigParser()
    if not cfg.read(os.path.join(BASE_DIR, 'config.ini'), encoding='utf-8'):
        raise SystemExit('config.ini 파일이 없어요.')
    c = cfg['settings']
    menu_url = c.get('menu_web_app_url', fallback='').strip()
    menu_key = c.get('menu_pc_key', fallback='').strip()
    if not menu_url or not menu_key:
        raise SystemExit('config.ini 에 menu_web_app_url / menu_pc_key 를 넣어 주세요. (설치안내 참고)')
    return {
        'webapp': menu_url, 'key': menu_key,
        'bo_id': c.get('backoffice_id').strip(), 'bo_pw': c.get('backoffice_password').strip(),
        'pc': c.get('pc_name', fallback='').strip() or socket.gethostname(),
    }


# ---------------- Apps Script 통신 ----------------
def api_get(cfg, **params):
    url = cfg['webapp'] + '?' + urllib.parse.urlencode(dict(params, k=cfg['key']))
    with urllib.request.urlopen(url, timeout=120) as r:
        return json.loads(r.read().decode('utf-8'))


def api_post(cfg, payload):
    data = json.dumps(dict(payload, k=cfg['key'])).encode('utf-8')
    req = urllib.request.Request(cfg['webapp'], data=data, headers={'Content-Type': 'text/plain;charset=utf-8'}, method='POST')
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode('utf-8'))


# ---------------- 백오피스 ----------------
class LoginError(RuntimeError):
    pass


def login(page, cfg):
    page.goto(BACKOFFICE + '/authentication/login', wait_until='domcontentloaded')
    page.get_by_placeholder('아이디를 입력해주세요.').fill(cfg['bo_id'])
    page.get_by_placeholder('비밀번호를 입력해주세요.').fill(cfg['bo_pw'])
    page.get_by_role('button', name='로그인').click()
    try:
        page.wait_for_url(lambda u: '/authentication/login' not in u, timeout=30000)
    except Exception:
        raise LoginError('백오피스 로그인 실패 (비밀번호가 바뀌었는지 config.ini 확인)')
    log.info('백오피스 로그인 완료')


def _save_url_re():
    path = re.escape(EXTERIOR_SAVE_PATH).replace(re.escape('{ID}'), r'([0-9a-fA-F-]{36})')
    return re.escape(API_HOST) + path


def _multipart_fields(buf):
    return re.findall(rb'Content-Disposition:\s*form-data;\s*name="([^"]+)"', buf or b'', flags=re.I)


def guard(page, store_id, store_text, add_count, expected):
    """안전장치 (화이트리스트): 서버로 가는 변경 요청은 '외관 사진 저장' 하나만 허용.
    담긴 칸이 외관 사진 칸뿐이고, 새 사진 장수·사진 개수·기존 사진 유지가 모두 맞을 때만 통과.
    그 밖의 변경 요청은 서버로 보내지 않고 화면에는 성공처럼 응답해요."""
    blocked, violations = [], []
    img_re = re.escape(EXTERIOR_IMAGE_PREFIX) + r'\d+'

    def check(req, target_id):
        # 매장 정보 주소(/v2/stores/{ID})면 지금 연 매장의 식별자와 정확히 같아야 해요
        if '/services/' in EXTERIOR_SAVE_PATH:
            if target_id not in store_text:
                return '이 매장의 저장 주소가 아님'
        elif target_id.lower() != store_id.lower():
            return '다른 매장의 저장 주소 (' + target_id[:8] + '…)'
        buf = req.post_data_buffer or b''
        names = [n.decode('utf-8', 'replace') for n in _multipart_fields(buf)]
        if not names:
            return '저장 내용 확인 불가'
        extra = [n for n in names if n != EXTERIOR_COUNT_FIELD and not re.fullmatch(img_re, n)]
        if extra:
            return '외관 사진 외의 칸이 포함됨: ' + ', '.join(sorted(set(extra)))[:80]
        image_fields = [n for n in names if n != EXTERIOR_COUNT_FIELD]
        new_files = len(re.findall(rb'Content-Disposition:\s*form-data;\s*name="' + img_re.encode() + rb'";\s*filename=', buf, flags=re.I))
        m = re.search(rb'name="' + re.escape(EXTERIOR_COUNT_FIELD).encode() + rb'"\r?\n(?:[^\r\n]+\r?\n)*\r?\n(\d+)', buf)
        count = int(m.group(1)) if m else -1
        if new_files != add_count:
            return f'새로 올리는 사진 장수가 다름 ({new_files}장)'
        if count != len(image_fields):
            return '사진 개수 정보가 맞지 않음'
        if count != expected.get('existing', 0) + add_count:
            return f'기존 외관 사진이 빠질 수 있음 (기존 {expected.get("existing", 0)}장 + 새 {add_count}장 ≠ {count}장)'
        return None

    save_re = _save_url_re()

    def handler(route):
        req = route.request
        url = req.url.split('?')[0]
        if req.method in ('GET', 'HEAD', 'OPTIONS') or '/auth/' in url:
            return route.fallback()
        m = re.fullmatch(save_re, url)
        if req.method == 'PUT' and m:
            try:
                problem = check(req, m.group(1))
            except Exception as e:
                problem = '저장 내용 확인 불가: ' + str(e)[:60]
            if problem is None and not CONFIGURED:
                problem = '설정 확인 전이라 저장하지 않았어요 (CONFIGURED = False)'
            if problem is None:
                return route.fallback()
            violations.append(problem)
            return route.abort()
        blocked.append(req.method + ' ' + url)
        try:
            body = req.post_data or '{}'
            json.loads(body)
        except Exception:
            body = '{}'
        return route.fulfill(status=200, content_type='application/json', body=body)

    page.route(API_HOST + '/**', handler)
    return blocked, violations


def save_debug(page, trail, note):
    try:
        page.screenshot(path=os.path.join(BASE_DIR, 'exterior_debug.png'), full_page=False)
    except Exception:
        pass
    try:
        with open(os.path.join(BASE_DIR, 'exterior_debug.txt'), 'w', encoding='utf-8') as fh:
            fh.write(note + '\n\n' + '\n'.join(trail))
    except Exception:
        pass


def close_extra_dialogs(page):
    for _ in range(3):
        try:
            btn = page.get_by_role('button', name='닫기', exact=True).last
            btn.wait_for(state='visible', timeout=3000)
            btn.click()
        except Exception:
            return


def upload_exterior(page, store_id, files):
    """매장 화면의 외관 사진 칸에 사진을 추가하고 저장. 성공하면 올린 장수를 돌려줘요."""
    save_re = _save_url_re()

    def is_store_get(resp):
        return resp.url.split('?')[0] == f'{API_HOST}/v2/stores/{store_id}' and resp.request.method == 'GET'
    # 1. 매장 화면 바로 열기 (매장 정보가 다 불러와질 때까지 기다림)
    with page.expect_response(is_store_get, timeout=60000) as store_info:
        page.goto(f'{BACKOFFICE}/store-management/stores-v2/{store_id}/information', wait_until='domcontentloaded')
    store_text = store_info.value.text()
    try:
        page.wait_for_load_state('networkidle', timeout=30000)
    except Exception:
        pass
    page.wait_for_timeout(3000)

    # 2. 안전장치
    expected = {}
    blocked, violations = guard(page, store_id, store_text, len(files), expected)
    trail = []
    page.on('request', lambda r: trail.append('REQ  ' + r.method + ' ' + r.url.split('?')[0]) if r.url.startswith(API_HOST) or 's3.' in r.url else None)
    page.on('response', lambda r: trail.append('RESP ' + str(r.status) + ' ' + r.request.method + ' ' + r.url.split('?')[0]) if r.url.startswith(API_HOST) or 's3.' in r.url else None)

    # 3. 사람처럼 사진 넣기 (라벨 글자로 칸 찾기, class 이름은 쓰지 않음)
    label = page.locator('label', has_text=EXTERIOR_LABEL).first
    try:
        label.wait_for(timeout=30000)
    except Exception:
        save_debug(page, trail, f'라벨 「{EXTERIOR_LABEL}」 없음')
        raise RuntimeError(f'매장 화면에서 「{EXTERIOR_LABEL}」 칸을 찾지 못했어요 (라벨 글자 확인)')
    label.scroll_into_view_if_needed()
    section = label.locator('xpath=ancestor::*[.//*[contains(normalize-space(.), "클릭하여 업로드")]][1]')
    imgs_before = section.locator('img').count()
    # 기존 '실제' 사진 수: 사진이 없을 때 보이는 기본 그림(가게 아이콘)은 빼고 셈
    #   실제 사진은 외부 저장소 주소(http…)로 보이고, 기본 그림은 백오피스 내장 그림·data: 주소라서 구분해요
    real_before = section.evaluate(
        "(el, bo) => [...el.querySelectorAll('img')].filter(i => /^https?:/.test(i.src) && !i.src.startsWith(bo)).length", BACKOFFICE)
    expected['existing'] = real_before
    log.info('기존 사진: 이미지 %d개 중 실제 사진 %d장', imgs_before, real_before)
    dropzone = section.get_by_text('클릭하여 업로드').first
    dropzone.scroll_into_view_if_needed()
    with page.expect_file_chooser(timeout=15000) as fc:
        dropzone.click()
    fc.value.set_files(files)
    for _ in range(20):
        if section.locator('img').count() >= imgs_before + len(files):
            break
        page.wait_for_timeout(500)
    else:
        save_debug(page, trail, '외관 칸에 사진이 안 들어감')
        raise RuntimeError('외관 사진 칸에 사진이 들어가지 않았어요')
    page.wait_for_timeout(800)

    # 4. 저장하기 → 확인 [저장] → 안내 [닫기], 저장 응답 최대 90초 대기
    saved = {}

    def on_resp(r):
        if re.fullmatch(save_re, r.url.split('?')[0]) and r.request.method == 'PUT':
            saved['status'] = r.status
    page.on('response', on_resp)
    page.get_by_role('button', name='저장하기').last.click()
    confirmed, deadline = False, time.time() + 90
    while time.time() < deadline and 'status' not in saved and not violations:
        try:
            if not confirmed:
                b = page.get_by_role('button', name='저장', exact=True)
                if b.count() and b.last.is_visible():
                    b.last.click()
                    confirmed = True
            c = page.get_by_role('button', name='닫기', exact=True)
            if c.count() and c.last.is_visible():
                c.last.click()
        except Exception:
            pass
        page.wait_for_timeout(700)
    page.remove_listener('response', on_resp)

    # 5. 결과 확인
    if violations:
        save_debug(page, trail + ['BLOCKED ' + b for b in blocked], '안전장치: ' + violations[0])
        raise RuntimeError('안전장치가 저장을 막았어요: ' + violations[0] + ' (아무것도 바뀌지 않았어요)')
    if 'status' not in saved:
        save_debug(page, trail + ['BLOCKED ' + b for b in blocked], '외관 저장 요청 없음')
        raise RuntimeError('외관 사진 저장 요청이 나가지 않았어요')
    if saved['status'] != 200:
        save_debug(page, trail, f'응답 {saved["status"]}')
        raise RuntimeError(f'백오피스 저장 실패 (응답 {saved["status"]})')
    page.wait_for_timeout(1500)
    close_extra_dialogs(page)
    if blocked:
        log.info('다른 변경 요청을 막았어요 (변경 없음): %s', ', '.join(blocked))
    return len(files)


def save_photos(item_files, folder):
    """Apps Script 에서 받은 사진을 임시 폴더에 저장 (점주 페이지에서 이미 JPG로 바꿔서 올려요)"""
    paths = []
    for i, f in enumerate(item_files, 1):
        ext = '.png' if 'png' in f.get('mime', '') else '.jpg'
        p = os.path.join(folder, f'exterior_{i}{ext}')
        with open(p, 'wb') as fh:
            fh.write(base64.b64decode(f['b64']))
        paths.append(p)
    return paths


# ---------------- 실행 ----------------
def run(show=False, test_store=None):
    cfg = load_config()
    if not test_store:
        pending = api_get(cfg, action='extPending')
        if not pending.get('ok'):
            raise RuntimeError('Apps Script 응답 오류: ' + str(pending))
        items = pending.get('items', [])
        if not items:
            return
        log.info('외관 사진 올릴 매장 %d곳', len(items))

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not show)
        page = browser.new_page()
        try:
            login(page, cfg)
        except LoginError as e:
            log.error(str(e))
            if not test_store:  # 매장 상태는 그대로 두고(다음 실행 때 다시 시도) 슬랙에만 알림 (6시간에 한 번)
                try:
                    api_post(cfg, {'action': 'extNotice', 'pc': cfg['pc'], 'error': str(e)})
                except Exception:
                    pass
            browser.close()
            raise

        if test_store:
            sample = os.path.join(BASE_DIR, 'sample.jpg')
            if not os.path.exists(sample):
                raise SystemExit('sample.jpg 파일을 exterior_uploader.py 옆에 넣어 주세요.')
            n = upload_exterior(page, test_store, [sample])
            print(f'테스트 업로드 성공: {n}장 → 매장 {test_store}' if CONFIGURED else '테스트 끝 (CONFIGURED = False 라 실제 저장은 막았어요)')
            browser.close()
            return

        for it in items:
            claim = api_post(cfg, {'action': 'extClaim', 's': it['s'], 'pc': cfg['pc']})
            if not claim.get('ok'):
                log.info('건너뜀 (%s): %s', it['n'], claim)
                continue
            try:
                photos = api_get(cfg, action='extPhotos', s=it['s'])
                if not photos.get('ok') or not photos.get('files'):
                    raise RuntimeError('사진을 받지 못했어요: ' + str(photos.get('error')))
                with tempfile.TemporaryDirectory() as tmp:
                    paths = save_photos(photos['files'], tmp)
                    n = upload_exterior(page, it['s'], paths)
                api_post(cfg, {'action': 'extDone', 's': it['s'], 'pc': cfg['pc'], 'ok': True, 'count': n})
                log.info('완료 %s %d장', it['n'], n)
            except Exception as e:
                log.exception('실패 %s', it['n'])
                try:
                    api_post(cfg, {'action': 'extDone', 's': it['s'], 'pc': cfg['pc'], 'ok': False, 'error': str(e)[:200]})
                except Exception:
                    log.exception('실패 기록도 못 함')
        browser.close()


def main():
    args = sys.argv[1:]
    show = '--show' in args
    test_store = None
    if '--test' in args:
        i = args.index('--test')
        test_store = args[i + 1] if i + 1 < len(args) else None
        if not test_store:
            raise SystemExit('사용법: python exterior_uploader.py --test 매장ID')
    lock_path = os.path.join(tempfile.gettempdir(), 'exterior_uploader.lock')
    try:
        if os.path.exists(lock_path) and time.time() - os.path.getmtime(lock_path) < 20 * 60:
            return
        open(lock_path, 'w').close()
        run(show=show, test_store=test_store)
    except SystemExit:
        raise
    except Exception:
        log.exception('실행 오류')
        if show or test_store:
            raise
    finally:
        try:
            os.remove(lock_path)
        except OSError:
            pass


if __name__ == '__main__':
    main()
