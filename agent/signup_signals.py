"""Shared, conservative public account-creation signal detection."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

# These phrases indicate self-registration/account creation rather than ordinary
# academic course registration. Keep language-neutral route cues separate from
# visible text so a page URL or same-site signup link can also trigger a block.
_ACCOUNT_CREATION_RE = re.compile(
    r"create (?:an? )?(?:new )?(?:user|account)|create your account|"
    r"new user.{0,30}(?:register|sign[ -]?up)|new here.{0,30}register|"
    r"sign[ -]?up|self[ -]?register|"
    r"register (?:here|for an account|a new account)|new account|"
    r"crear (?:una )?(?:nueva )?cuenta|crear usuario|registrarse|darse de alta|"
    r"cadastre[ -]?se|criar (?:uma )?conta|criar usuário|registrar[ -]?se|"
    r"créer (?:un )?compte|créez (?:un )?compte|s’inscrire|s'inscrire|"
    r"konto erstellen|benutzerkonto anlegen|registrieren|"
    r"crea(?:re)? (?:un )?account|crea (?:un )?account|registrati|"
    r"account aanmaken|registreer|utwórz konto|załóż konto|zarejestruj się|"
    r"buat akun|daftar akun|registrasi akun|mendaftar akun|"
    r"hesap oluştur|yeni hesap|kayıt ol|kayit ol|üye ol|uye ol|"
    r"खाता बनाएं|खाता बनाएँ|नया खाता|साइन अप|नया उपयोगकर्ता पंजीकरण|"
    r"অ্যাকাউন্ট তৈরি|নতুন অ্যাকাউন্ট|নিবন্ধন করুন|"
    r"اکاؤنٹ بنائیں|نیا اکاؤنٹ|نیا صارف رجسٹر|"
    r"إنشاء حساب|انشاء حساب|تسجيل حساب جديد|إنشاء حساب جديد|"
    r"создать (?:новый )?(?:аккаунт|учетную запись)|"
    r"создать учетную запись|регистрация нового пользователя|зарегистрироваться|"
    r"tạo tài khoản|đăng ký tài khoản|đăng ký|"
    r"สมัครสมาชิก|สร้างบัญชี|ลงทะเบียนสมาชิก|"
    r"新規登録|アカウント作成|新しいアカウント|ユーザー登録|ユーザ登録|"
    r"创建(?:新)?(?:账户|帐号)|注册新用户|新用户注册|"
    r"建立(?:新)?(?:帳戶|帳號)|註冊新用戶|新用戶註冊|"
    r"회원가입|계정 만들기|새 계정 만들기",
    re.I,
)
_SIGNUP_ROUTE_RE = re.compile(
    r"(?:^|/)(?:signup|sign-up|register|self-register|register-account|"
    r"account/create|account/register|user/create|user/register|"
    r"login/signup\.php|criar-conta|crear-cuenta|crear-cuenta|cadastro|"
    r"inscription|inscription-compte|konto-erstellen|registrazione|"
    r"registrierung|hesap-olustur|uye-ol|kaydol|daftar-akun|"
    r"新規登録|アカウント作成|注册|註冊|회원가입|إنشاء-حساب|регистрация)"
    r"(?:\.[a-z0-9]+)?(?:/|$)",
    re.I,
)
_GENERIC_SIGNUP_CONTROL_RE = re.compile(
    r"^(?:register|registration|signup|sign up|create account|new account|"
    r"registrarse|registro|cadastre-se|criar conta|créer un compte|s'inscrire|"
    r"registrieren|crea account|registrati|buat akun|daftar akun|kayıt ol|"
    r"hesap oluştur|खाता बनाएं|অ্যাকাউন্ট তৈরি|إنشاء حساب|создать аккаунт|"
    r"зарегистрироваться|đăng ký|สมัครสมาชิก|新規登録|アカウント作成|注册|註冊|회원가입)$",
    re.I,
)


def public_signup_signal(html: str, page_url: str) -> str:
    """Return a rejection reason if the page exposes account self-registration."""
    soup = BeautifulSoup(html or "", "html.parser")
    normalized_url = unicodedata.normalize("NFC", page_url or "")
    if _SIGNUP_ROUTE_RE.search(urlsplit(normalized_url).path or ""):
        return "public signup signal: candidate URL is an account-creation route"

    page_text = unicodedata.normalize("NFC", soup.get_text(" ", strip=True))
    if _ACCOUNT_CREATION_RE.search(page_text):
        return "public signup signal: account-creation wording visible on page"

    host = (urlsplit(normalized_url).hostname or "").lower().rstrip(".")
    for control in soup.find_all(["a", "button", "input"]):
        label = " ".join([
            control.get_text(" ", strip=True), str(control.get("value") or ""),
            str(control.get("aria-label") or ""), str(control.get("title") or ""),
        ]).strip()
        label = " ".join(label.split())
        label = unicodedata.normalize("NFC", label)
        if label and _GENERIC_SIGNUP_CONTROL_RE.search(label):
            return "public signup signal: account-registration control visible"
        if label and _ACCOUNT_CREATION_RE.search(unicodedata.normalize("NFC", label)):
            href = str(control.get("href") or "").strip()
            if control.name != "a" or not href:
                return "public signup signal: account-creation control visible"
            target = urljoin(normalized_url, href)
            target_host = (urlsplit(target).hostname or "").lower().rstrip(".")
            if target_host == host and _SIGNUP_ROUTE_RE.search(urlsplit(target).path or ""):
                return "public signup signal: same-site account-creation link visible"

    for form in soup.find_all("form", action=True):
        action = urljoin(normalized_url, str(form.get("action") or ""))
        if ((urlsplit(action).hostname or "").lower().rstrip(".") == host
                and _SIGNUP_ROUTE_RE.search(urlsplit(action).path or "")):
            return "public signup signal: same-site account-creation form route visible"
    return ""
