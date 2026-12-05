# -*- coding: utf-8 -*-
import functools
import sys
from contextlib import contextmanager

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from fabric import Connection, task

# Configurações do Servidor e Repositório
# Podem ser preenchidas aqui ou deixadas em branco (o script perguntará interativamente)
username = ""  # nome da conta criada no servidor, ex: "meusite"
host = ""  # IP ou domínio do servidor
repositorio = ""  # URL git do projeto, ex: "git@github.com:usuario/projeto.git"
branch = "main"
app_type = ""  # "python" (Django), "php" ou "npm" (Node.js/frontend) - auto-detecta se vazio


def _prompt_if_missing(name, prompt_text):
    """Se a variável global (username/host/repositorio) ainda estiver vazia, pergunta o valor."""
    value = globals()[name]
    while not value:
        value = input(prompt_text).strip()
    globals()[name] = value
    return value


def _ensure_server_config():
    _prompt_if_missing("username", "Nome da conta criada no servidor (ex: meusite): ")
    _prompt_if_missing("host", "IP ou domínio do servidor: ")


def _ensure_repositorio():
    _prompt_if_missing(
        "repositorio",
        "URL git do projeto (ex: git@github.com:usuario/projeto.git): ",
    )


def _prod_server():
    return f"{username}@{host}"


def _get_app_type(explicit_type=None, conn=None, interactive=True):
    """Identifica o tipo de aplicação: 'python', 'php' ou 'npm'."""
    if explicit_type:
        val = str(explicit_type).strip().lower()
        if val in ("1", "python", "py", "django"):
            return "python"
        if val in ("2", "php", "laravel"):
            return "php"
        if val in ("3", "npm", "node", "nodejs", "frontend"):
            return "npm"
        return val

    configured = globals().get("app_type", "").strip().lower()
    if configured:
        if configured in ("1", "python", "py", "django"):
            return "python"
        if configured in ("2", "php", "laravel"):
            return "php"
        if configured in ("3", "npm", "node", "nodejs", "frontend"):
            return "npm"

    # Detecção local
    import os
    if os.path.exists("manage.py") or os.path.exists("requirements.txt") or os.path.exists("Pipfile"):
        return "python"
    if os.path.exists("composer.json") or os.path.exists("artisan"):
        return "php"
    if os.path.exists("package.json"):
        return "npm"

    # Detecção remota
    if conn:
        for base in (f"/home/{username}/project", f"/home/{username}/public_html"):
            res = conn.run(f"test -f {base}/manage.py || test -f {base}/requirements.txt", warn=True, hide=True)
            if res.ok:
                return "python"
            res = conn.run(f"test -f {base}/composer.json || test -f {base}/artisan", warn=True, hide=True)
            if res.ok:
                return "php"
            res = conn.run(f"test -f {base}/package.json", warn=True, hide=True)
            if res.ok:
                return "npm"

    if not interactive:
        return "python"

    escolha = input(
        "Tipo de aplicação para deploy:\n1) Python / Django\n2) PHP\n3) NPM (Node.js)\nEscolha a linguagem [1]: "
    ).strip().lower()
    if escolha in ("2", "php"):
        return "php"
    if escolha in ("3", "npm", "node", "nodejs"):
        return "npm"
    return "python"


def _project_path(conn=None):
    if conn:
        res_pub = conn.run(f"test -d /home/{username}/public_html/.git", warn=True, hide=True)
        if res_pub.ok:
            return f"/home/{username}/public_html"
    return f"/home/{username}/project"


def _env_path():
    return f"/home/{username}/env/bin/activate"


def confirm(question, default=True):
    suffix = "[Y/n]" if default else "[y/N]"
    resp = input(f"{question} {suffix} ").strip().lower()
    if not resp:
        return default
    return resp in ("y", "yes")


@functools.lru_cache(maxsize=1)
def get_connection():
    """Cria (uma única vez por execução) a conexão SSH com o servidor configurado."""
    _ensure_server_config()
    return Connection(host=host, user=username)


@functools.lru_cache(maxsize=None)
def get_root_connection(root_user="root"):
    """Conexão SSH como root (ou outro usuário com privilégios) para comandos que
    exigem apt-get/systemctl/supervisorctl reread-update. Muitos servidores não têm
    sudo sem senha configurado para o usuário do projeto (`username`) — só root, via
    chave SSH própria — então esses comandos administrativos usam essa conexão em vez
    de `conn.sudo(...)`, que ficaria travado pedindo senha interativa."""
    _ensure_server_config()
    return Connection(host=host, user=root_user)


@contextmanager
def remote_project():
    """Conexão posicionada dentro do diretório do projeto no servidor."""
    conn = get_connection()
    target_path = _project_path(conn)
    with conn.cd(target_path):
        yield conn


def log(message):
    print(f"\n{'=' * 62}\n{message}\n{'=' * 62}\n")


def _detect_domain(conn):
    """Lê o domínio configurado no vhost Nginx (/etc/nginx/sites-enabled/<conta>.conf,
    com fallback para sites-available e legado ~/nginx.conf) — evita precisar de mais
    uma variável pra configurar à mão. Ignora os `server_name` auxiliares (static./media.)
    do template Python e funciona também com os templates de PHP (`.dominio`) e Node.js."""
    res = conn.run(
        f"grep -h 'server_name ' "
        f"/etc/nginx/sites-enabled/{username}.conf "
        f"/etc/nginx/sites-available/{username}.conf "
        f"/home/{username}/nginx.conf 2>/dev/null "
        "| grep -v 'static\\.' | grep -v 'media\\.' | head -1",
        warn=True, hide=True,
    )
    if not res.ok or not res.stdout.strip():
        return None
    parts = res.stdout.strip().rstrip(";").split()
    if len(parts) < 2:
        return None
    return parts[1].lstrip(".")


def _bootstrap_project(conn, app_t=None):
    """Instala dependências e prepara o ambiente conforme a linguagem do projeto."""
    t = _get_app_type(explicit_type=app_t, conn=conn, interactive=False)
    target = _project_path(conn)
    with remote_project() as c_proj:
        if t == "python":
            c_proj.run(f"source {_env_path()} && pip install -U pip")
            c_proj.run(f"test -f requirements.txt && source {_env_path()} && pip install -r requirements.txt || true")
            c_proj.run(f"test -f manage.py && source {_env_path()} && python manage.py migrate --noinput || true")
            res = c_proj.run(f"test -f manage.py && source {_env_path()} && python manage.py compilemessages", warn=True)
            if res.failed:
                log("AVISO: gettext não instalado no servidor. Para instalar, execute: fab install-gettext")
            res_pkg = c_proj.run("test -f package.json", warn=True, hide=True)
            if res_pkg.ok:
                c_proj.run("npm install --no-audit && (grep -q '\"build\"' package.json && npm run build || true)", warn=True)
            c_proj.run(f"test -f manage.py && source {_env_path()} && python manage.py collectstatic --noinput || true")
        elif t == "php":
            if target == f"/home/{username}/project":
                res_pub = conn.run(f"test -d /home/{username}/project/public", warn=True, hide=True)
                pub_target = f"/home/{username}/project/public" if res_pub.ok else f"/home/{username}/project"
                conn.run(f"test -d /home/{username}/public_html/.git || (test -L /home/{username}/public_html || rm -rf /home/{username}/public_html)", warn=True)
                conn.run(f"test -e /home/{username}/public_html || ln -sfn {pub_target} /home/{username}/public_html", warn=True)

            res_comp = c_proj.run("test -f composer.json", warn=True, hide=True)
            if res_comp.ok:
                res_which = c_proj.run("which composer", warn=True, hide=True)
                if res_which.ok:
                    c_proj.run("composer install --no-dev --optimize-autoloader --no-interaction", warn=True)
                else:
                    log("AVISO: composer não encontrado no PATH do servidor.")
            res_pkg = c_proj.run("test -f package.json", warn=True, hide=True)
            if res_pkg.ok:
                c_proj.run("test -d node_modules || npm install --no-audit --no-fund", warn=True)
                c_proj.run("grep -q '\"build\"' package.json && npm run build || true", warn=True)
        elif t == "npm":
            c_proj.run("test -f package-lock.json && npm ci --prefer-offline --no-audit || npm install --no-audit", warn=True)
            res_build = c_proj.run("grep -q '\"build\"' package.json", warn=True, hide=True)
            if res_build.ok:
                c_proj.run("npm run build")
                c_proj.run("test -d build && (test -d dist || ln -s build dist) || true", warn=True)


@task
def health_check(c, wait=5, path="/"):
    """Espera alguns segundos e confere se o site está respondendo (via Nginx, do
    jeito que um visitante real chegaria) depois do deploy/restart. Detecta o domínio
    sozinho a partir do ~/nginx.conf — não precisa configurar nada. Roda sozinho no
    fim de `fab deploy`, mas também pode ser chamado à parte: `fab health-check` (ou
    `fab health-check --wait=10 --path=/login/` pra esperar mais ou checar outra rota)."""
    import time

    conn = get_connection()
    wait = int(wait)
    if wait > 0:
        log(f"Aguardando {wait}s para Nginx/Supervisor terminarem de reiniciar...")
        time.sleep(wait)

    domain = _detect_domain(conn)
    if not domain:
        log("AVISO: não consegui detectar o domínio na configuração do Nginx — pulei a checagem de saúde.")
        return None

    target_path = path if path.startswith("/") else f"/{path}"
    result = conn.run(
        f'curl -s -o /dev/null -w "%{{http_code}}" -L -k --max-time 15 '
        f'--resolve {domain}:80:127.0.0.1 --resolve {domain}:443:127.0.0.1 '
        f'http://{domain}{target_path}',
        warn=True, hide=True,
    )
    code = (result.stdout or "").strip()
    ok = code[:1] in ("2", "3")
    if ok:
        log(f"✔ Site respondendo em {domain} (HTTP {code})")
    else:
        log(
            f"✖ ATENÇÃO: {domain} respondeu HTTP '{code or '???'}' (esperado 2xx/3xx) — "
            f'confira os logs: fab manage --cmd="..." / supervisorctl tail {username} / '
            f"/home/{username}/logs/error.log no servidor!"
        )
    return ok


@task
def install_gettext(c):
    """Instala o pacote gettext (msgfmt) no servidor Linux."""
    log("Instalando gettext no servidor")
    get_root_connection().run("apt-get update && apt-get install -y gettext", warn=True)


@task
def install_redis(c):
    """Instala e habilita o Redis no servidor (broker do Celery, projetos Python)."""
    log("Instalando Redis no servidor")
    root = get_root_connection()
    root.run("apt-get update && apt-get install -y redis-server", warn=True)
    root.run("systemctl enable --now redis-server", warn=True)


@task
def setup_celery(c):
    """Bootstrap completo do Celery no servidor: instala o Redis e migra o Supervisor
    para gunicorn + worker + beat (projetos Python). Rode uma vez só — depois `fab
    deploy`/`fab restart` já mantêm os três processos no ar."""
    install_redis(c)
    fix_supervisor(c, celery=True)


@task
def show_key(c):
    """Exibe ou gera a chave pública SSH do servidor para cadastrar no GitHub."""
    conn = get_connection()
    conn.run("mkdir -p ~/.ssh")
    conn.run("test -f ~/.ssh/id_rsa.pub || ssh-keygen -t rsa -b 4096 -N '' -f ~/.ssh/id_rsa")
    log("CHAVE PÚBLICA SSH DO SERVIDOR (Copie e adicione no GitHub > Deploy Keys):")
    conn.run("cat ~/.ssh/id_rsa.pub")


@task
def config(c, app_type=None):
    """Configura o servidor pela primeira vez (chaves SSH, clone e bootstrap)."""
    conn = get_connection()
    _ensure_repositorio()

    log("1. GERANDO CHAVE SSH E REGISTRANDO GITHUB NO KNOWN_HOSTS")
    conn.run("mkdir -p ~/.ssh")
    conn.run("test -f ~/.ssh/id_rsa.pub || ssh-keygen -t rsa -b 4096 -N '' -f ~/.ssh/id_rsa")
    conn.run("ssh-keyscan -t rsa,ed25519 github.com >> ~/.ssh/known_hosts 2>/dev/null || true")

    log("CHAVE PÚBLICA SSH:")
    conn.run("cat ~/.ssh/id_rsa.pub")
    input("\n➡ Copie a chave acima, adicione no GitHub > Settings > Deploy Keys > Add deploy key\nDepois tecle ENTER aqui para continuar...")

    target = _project_path(conn)
    log("2. CLONANDO REPOSITÓRIO")
    conn.run(f"test -d {target}/.git || (rm -rf {target} && git clone {repositorio} {target})")

    log("3. PREPARANDO AMBIENTE E DEPENDÊNCIAS")
    _bootstrap_project(conn, app_t=app_type)
    log("Configuração inicial concluída! Execute: fab deploy")


@task
def reclone(c, app_type=None):
    """Apaga a pasta do projeto no servidor e clona novamente a partir do zero."""
    conn = get_connection()
    _ensure_repositorio()

    log("1. REGISTRANDO GITHUB NO KNOWN_HOSTS")
    conn.run("mkdir -p ~/.ssh")
    conn.run("ssh-keyscan -t rsa,ed25519 github.com >> ~/.ssh/known_hosts 2>/dev/null || true")

    target = _project_path(conn)
    if not confirm(f"ATENÇÃO: Deseja apagar {target} no servidor e clonar de novo?", default=False):
        log("Operação cancelada.")
        return

    log("2. CLONANDO NOVAMENTE O REPOSITÓRIO")
    conn.run(f"rm -rf {target}")
    conn.run(f"git clone {repositorio} {target}")

    log("3. PREPARANDO AMBIENTE E DEPENDÊNCIAS")
    _bootstrap_project(conn, app_t=app_type)
    restart(c)
    nginx_restart(c)
    log("✔ Projeto reclonado e configurado com sucesso!")


@task
def npm_install(c):
    """Instala dependências do NPM no servidor."""
    log("Instalando dependências do NPM no servidor")
    with remote_project() as conn:
        conn.run(
            "test -f package-lock.json && npm ci --prefer-offline --no-audit || npm install --no-audit"
        )


@task
def npm_build(c):
    """Executa 'npm run build' no servidor se package.json e o script existirem."""
    with remote_project() as conn:
        res = conn.run("test -f package.json", warn=True, hide=True)
        if res.ok:
            log("Verificando e compilando assets NPM no servidor")
            conn.run("test -d node_modules || npm install --no-audit --no-fund", warn=True)
            res_build = conn.run("grep -q '\"build\"' package.json 2>/dev/null", warn=True, hide=True)
            if res_build.ok:
                conn.run("npm run build")
                conn.run("test -d build && (test -d dist || ln -s build dist) || true", warn=True)


@task
def update_composer(c):
    """Atualiza dependências do Composer no servidor se composer.json existir."""
    with remote_project() as conn:
        res = conn.run("test -f composer.json", warn=True, hide=True)
        if res.ok:
            log("Atualizando dependências do Composer no servidor")
            res_c = conn.run("which composer", warn=True, hide=True)
            if res_c.ok:
                conn.run("composer install --no-dev --optimize-autoloader --no-interaction")
            else:
                log("AVISO: composer não encontrado no PATH do servidor.")


@task
def reload_php(c):
    """Recarrega os serviços PHP-FPM e Nginx no servidor."""
    log("Recarregando serviços PHP e Nginx")
    get_root_connection().run("systemctl reload 'php*-fpm' || systemctl reload php-fpm || true", warn=True)
    nginx_reload(c)


@task
def deploy_python(c):
    """Executa o ciclo completo de deploy para aplicações Python / Django."""
    log("Iniciando deploy da aplicação Python / Django")
    pull(c)
    push(c)
    remote_pull(c)
    update_requirements(c)
    npm_build(c)
    remote_migrate_all(c)
    translate_remote(c)
    collectstatic(c)
    restart(c)
    log("✔ Deploy Python / Django concluído com sucesso!")
    health_check(c)


@task
def deploy_php(c):
    """Executa o ciclo completo de deploy para aplicações PHP."""
    log("Iniciando deploy da aplicação PHP")
    pull(c)
    push(c)
    remote_pull(c)
    conn = get_connection()
    target = _project_path(conn)
    if target == f"/home/{username}/project":
        res_pub = conn.run(f"test -d /home/{username}/project/public", warn=True, hide=True)
        pub_target = f"/home/{username}/project/public" if res_pub.ok else f"/home/{username}/project"
        conn.run(f"test -d /home/{username}/public_html/.git || (test -L /home/{username}/public_html || rm -rf /home/{username}/public_html)", warn=True)
        conn.run(f"test -e /home/{username}/public_html || ln -sfn {pub_target} /home/{username}/public_html", warn=True)
    update_composer(c)
    npm_build(c)
    with remote_project() as c_proj:
        res_art = c_proj.run("test -f artisan", warn=True, hide=True)
        if res_art.ok:
            log("Executando comandos Artisan (Laravel)")
            c_proj.run("php artisan migrate --force", warn=True)
            c_proj.run("php artisan config:cache", warn=True)
            c_proj.run("php artisan route:cache", warn=True)
            c_proj.run("php artisan view:cache", warn=True)
    reload_php(c)
    log("✔ Deploy PHP concluído com sucesso!")
    health_check(c)


@task
def deploy_npm(c):
    """Executa o ciclo completo de deploy para aplicações NPM / Node.js."""
    log("Iniciando deploy da aplicação NPM / Node.js")
    pull(c)
    push(c)
    remote_pull(c)
    npm_install(c)
    npm_build(c)
    conn = get_connection()
    st = conn.run(f"sudo /usr/local/bin/supervisorctl-restricted {username} status", warn=True, hide=True)
    if st.failed:
        st = conn.run(f"supervisorctl status {username}", warn=True, hide=True)
    if st.ok and "ERROR (no such process)" not in st.stdout:
        restart(c)
    log("✔ Deploy NPM / Node.js concluído com sucesso!")
    health_check(c)


@task
def deploy(c, app_type=None):
    """Executa o ciclo completo de deploy em produção (auto-detecta Python, PHP ou NPM)."""
    conn = get_connection()
    t = _get_app_type(explicit_type=app_type, conn=conn)
    log(f"Iniciando deploy para: {t.upper()}")
    if t == "python":
        deploy_python(c)
    elif t == "php":
        deploy_php(c)
    elif t == "npm":
        deploy_npm(c)
    else:
        log(f"Tipo de aplicação '{t}' não reconhecido. Use 'python', 'php' ou 'npm'.")


@task
def server(c):
    """Inicia o servidor de desenvolvimento local na porta 8000."""
    log("Iniciando servidor de desenvolvimento do Django")
    c.run("python manage.py runserver 0.0.0.0:8000")


@task
def status(c):
    """Exibe o status dos processos da aplicação no Supervisor de forma restrita."""
    log("Consultando status no Supervisor")
    conn = get_connection()
    res = conn.run(f"sudo /usr/local/bin/supervisorctl-restricted {username} status", warn=True)
    if res.failed:
        res = conn.run(f"supervisorctl status {username}:*", warn=True)
        if res.failed:
            conn.run(f"supervisorctl status {username}", warn=True)


@task
def restart(c):
    """Reinicia o processo da aplicação gerenciado pelo Supervisor (ou o grupo inteiro,
    se o projeto Python usa Celery — ver fix-supervisor) de forma segura e restrita."""
    log("Reiniciando aplicação no Supervisor")
    conn = get_connection()
    result = conn.run(f"sudo /usr/local/bin/supervisorctl-restricted {username} restart", warn=True)
    if result.failed:
        result = conn.run(f"supervisorctl restart {username}:*", warn=True)
        if result.failed:
            conn.run(f"supervisorctl restart {username}")


def _project_has_celery(conn, target):
    """Detecta se o projeto usa Celery (requirements.txt ou Pipfile citando o pacote)."""
    for reqfile in ("requirements.txt", "Pipfile"):
        res = conn.run(f"grep -qi celery {target}/{reqfile}", warn=True, hide=True)
        if res.ok:
            return True
    return False


@task
def fix_supervisor(c, app_type=None, port="8002", command="", celery=None):
    """Atualiza a configuração do Supervisor no servidor (/etc/supervisor/conf.d/<conta>.conf,
    exclusivo root; suporta Python, Node.js/NPM e, pra Python, Celery worker+beat) e reinicia.
    `celery` é auto-detectado (requirements.txt/Pipfile) se não for passado explicitamente
    (`fab fix-supervisor --celery=true/false`)."""
    t = _get_app_type(explicit_type=app_type, interactive=False)
    log(f"Atualizando configuração do Supervisor para '{username}' no servidor ({t})")
    conn = get_connection()
    target = _project_path(conn)

    use_celery = False
    if t == "python":
        if celery is None:
            use_celery = _project_has_celery(conn, target)
        else:
            use_celery = str(celery).strip().lower() in ("1", "true", "yes", "y")

    if t == "npm":
        cmd = command or "npm run start"
        ini_content = f"""[program:{username}]
command={cmd}
directory=/home/{username}/project
user={username}
autostart=true
autorestart=true
startsecs=3
startretries=3
stopwaitsecs=10
stopsignal=TERM
stopasgroup=true
killasgroup=true
redirect_stderr=false
stdout_logfile=/home/{username}/logs/node.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=5
stderr_logfile=/home/{username}/logs/{username}_error.log
stderr_logfile_maxbytes=10MB
stderr_logfile_backups=5
environment=HOST="127.0.0.1",BIND_HOST="127.0.0.1",PORT="{port}",NODE_ENV="production",PATH="/usr/local/bin:/usr/bin:/bin",LANG="pt_BR.UTF-8",LC_ALL="pt_BR.UTF-8"
"""
    elif use_celery:
        cmd = command or f"/home/{username}/env/bin/gunicorn --chdir /home/{username}/project --pythonpath /home/{username}/project -b 127.0.0.1:{port} --workers 3 --timeout 120 --keep-alive 5 config.wsgi:application"
        common_env = f'PYTHONPATH="/home/{username}/project",LANG="pt_BR.UTF-8",LC_ALL="pt_BR.UTF-8"'
        ini_content = f"""[program:{username}]
command={cmd}
directory=/home/{username}/project
user={username}
autostart=true
autorestart=true
startsecs=3
startretries=3
stopwaitsecs=10
stopsignal=QUIT
stopasgroup=true
killasgroup=true
redirect_stderr=false
stdout_logfile=/home/{username}/logs/gunicorn.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=5
stderr_logfile=/home/{username}/logs/{username}_error.log
stderr_logfile_maxbytes=10MB
stderr_logfile_backups=5
environment={common_env}

[program:{username}_celery_worker]
command=/home/{username}/env/bin/celery -A config worker -l info
directory=/home/{username}/project
user={username}
autostart=true
autorestart=true
startsecs=5
startretries=3
stopwaitsecs=30
stopsignal=TERM
stopasgroup=true
killasgroup=true
redirect_stderr=false
stdout_logfile=/home/{username}/logs/celery_worker.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=5
stderr_logfile=/home/{username}/logs/celery_worker_error.log
stderr_logfile_maxbytes=10MB
stderr_logfile_backups=5
environment={common_env}

[program:{username}_celery_beat]
command=/home/{username}/env/bin/celery -A config beat -l info --schedule=/home/{username}/logs/celerybeat-schedule.db --pidfile=/home/{username}/logs/celerybeat.pid
directory=/home/{username}/project
user={username}
autostart=true
autorestart=true
startsecs=3
startretries=3
stopwaitsecs=10
stopsignal=TERM
stopasgroup=true
killasgroup=true
redirect_stderr=false
stdout_logfile=/home/{username}/logs/celery_beat.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=5
stderr_logfile=/home/{username}/logs/celery_beat_error.log
stderr_logfile_maxbytes=10MB
stderr_logfile_backups=5
environment={common_env}

[group:{username}]
programs={username},{username}_celery_worker,{username}_celery_beat
"""
    else:
        cmd = command or f"/home/{username}/env/bin/gunicorn --chdir /home/{username}/project --pythonpath /home/{username}/project -b 127.0.0.1:{port} --workers 3 --timeout 120 --keep-alive 5 config.wsgi:application"
        ini_content = f"""[program:{username}]
command={cmd}
directory=/home/{username}/project
user={username}
autostart=true
autorestart=true
startsecs=3
startretries=3
stopwaitsecs=10
stopsignal=QUIT
stopasgroup=true
killasgroup=true
redirect_stderr=false
stdout_logfile=/home/{username}/logs/gunicorn.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=5
stderr_logfile=/home/{username}/logs/{username}_error.log
stderr_logfile_maxbytes=10MB
stderr_logfile_backups=5
environment=PYTHONPATH="/home/{username}/project",LANG="pt_BR.UTF-8",LC_ALL="pt_BR.UTF-8"
"""
    root = get_root_connection()
    detect = root.run(
        "for d in /etc/supervisor/conf.d /etc/supervisord.d /etc/supervisor.d; do "
        "if [ -d \"$d\" ]; then echo \"$d\"; break; fi; done",
        hide=True,
        warn=True,
    )
    supervisor_dir = (getattr(detect, "stdout", "") or "").strip() or "/etc/supervisor/conf.d"
    supervisor_dest = f"{supervisor_dir}/{username}.conf"
    root.run(f"mkdir -p {supervisor_dir}")
    root.run(f"cat << 'EOF' > {supervisor_dest}\n{ini_content}\nEOF")
    root.run(f"chown root:root {supervisor_dest} && chmod 644 {supervisor_dest}")
    root.run(f"rm -f /home/{username}/supervisor.ini", warn=True)
    root.run("supervisorctl reread", warn=True)
    root.run("supervisorctl update", warn=True)
    restart(c)
    status(c)
    log("✔ Supervisor atualizado e aplicação iniciada com sucesso!")


@task
def nginx_restart(c):
    """Reinicia o Nginx no servidor."""
    result = get_root_connection().run("systemctl restart nginx", warn=True, hide=True)
    if result.failed:
        log("Não foi possível reiniciar o nginx.")
    else:
        log("Nginx reiniciado com sucesso.")


@task
def nginx_reload(c):
    """Recarrega as configurações do Nginx."""
    log("Recarregando Nginx")
    get_root_connection().run("systemctl reload nginx", warn=True)


@task
def enable_ssl(c, dominio=None, root_user="root"):
    """Instala o Certbot e ativa SSL (HTTPS) gratuito da Let's Encrypt para o domínio."""
    import socket

    if not dominio:
        dominio = input("Digite o domínio para ativar o SSL (ex: meudominio.com ou futebol.meudominio.com): ").strip()

    log(f"Ativando SSL Let's Encrypt para {dominio}")

    # Valida quais subdomínios realmente respondem no DNS antes de chamar o Certbot
    candidatos = [dominio, f"www.{dominio}", f"static.{dominio}", f"media.{dominio}"]
    dominios_validos = []
    for d in candidatos:
        try:
            socket.gethostbyname(d)
            dominios_validos.append(d)
        except socket.error:
            pass

    if not dominios_validos:
        dominios_validos = [dominio]

    d_flags = " ".join([f"-d {d}" for d in dominios_validos])
    log(f"Domínios validados no DNS: {', '.join(dominios_validos)}")

    # Conecta como root para operações administrativas
    root_conn = get_root_connection(root_user)
    root_conn.run("apt-get update && apt-get install -y certbot python3-certbot-nginx", warn=True)
    root_conn.run(
        f"certbot --nginx --non-interactive --agree-tos --register-unsafely-without-email --expand {d_flags}"
    )
    root_conn.run("systemctl reload nginx", warn=True)
    log(f"✔ SSL ativado com sucesso para https://{dominio}!")


@task
def gunicorn(c):
    """Inicia o servidor de desenvolvimento local usando gunicorn."""
    log("Iniciando servidor de desenvolvimento local com gunicorn")
    c.run("gunicorn config.wsgi:application -w 4 -b 0.0.0.0:8000")


@task
def co(c):
    """Executa commit interativo local."""
    c.run("git commit -a")


@task
def commit_all(c):
    """Adiciona todos os arquivos e faz commit local."""
    c.run("git add .")
    c.run("git commit -a")


@task
def push(c):
    """Envia commits locais para o repositório remoto."""
    log("Enviando alterações locais para o GitHub")
    c.run(f"git push origin {branch}")


@task
def pull(c):
    """Atualiza a cópia local a partir do repositório remoto."""
    log("Atualizando cópia local")
    c.run(f"git pull origin {branch}")


@task
def commit_push(c, message=None):
    """Faz commit e push das alterações locais."""
    commit_all(c)
    pull(c)
    push(c)


@task
def remote_pull(c):
    """Atualiza a aplicação no servidor via git pull."""
    log("Atualizando código no servidor")
    with remote_project() as conn:
        conn.run(f"git pull origin {branch}")


@task
def cw(c):
    """Inicia o compass local no modo watch."""
    c.run("compass watch static")


@task
def compass_compile(c):
    """Compila o compass local."""
    c.run("compass compile static")


@task
def compress(c):
    """Comprime arquivos estáticos localmente."""
    c.run("python manage.py compress")


@task
def manage(c, cmd=""):
    """Executa um comando manage.py no servidor remoto."""
    if not cmd:
        cmd = input("Digite o comando para o manage.py (ex: migrate, check, dbshell): ").strip()
    with remote_project() as conn:
        conn.run(f"source {_env_path()} && python manage.py {cmd}", pty=True)


@task
def migrate(c):
    """Executa migrações do banco de dados no servidor."""
    log("Executando migrações no banco de dados")
    manage(c, "migrate --noinput")


@task
def createdb(c):
    """Sincroniza o banco de dados e executa migrações iniciais."""
    log("Criando e sincronizando banco de dados")
    manage(c, "migrate --noinput")


@task
def collectstatic(c):
    """Coleta e compacta arquivos estáticos no servidor."""
    log("Coletando arquivos estáticos")
    manage(c, "collectstatic --noinput")


@task
def remote_migrate_all(c):
    """Executa todas as migrações no servidor remoto."""
    log("Executando migrações em todas as aplicações")
    manage(c, "migrate --noinput")


@task
def translate(c):
    """Gera arquivos de tradução (.po) localmente."""
    c.run("python manage.py makemessages --all")


@task
def translate_remote(c):
    """Compila os arquivos de tradução (.mo) no servidor."""
    log("Compilando arquivos de tradução no servidor")
    conn = get_connection()
    with remote_project():
        conn.run(f"source {_env_path()} && python manage.py compilemessages", warn=True)


@task
def test(c):
    """Executa testes locais."""
    c.run("python manage.py test")


@task
def remote_test(c):
    """Executa os testes unitários no servidor remoto."""
    log("Executando testes no servidor")
    manage(c, "test")


@task
def revert(c):
    """Reverte o último commit na cópia local."""
    c.run("git reset --hard HEAD~1")


@task
def createsuperuser(c):
    """Cria um superusuário no servidor remoto."""
    log("Criando superusuário no servidor")
    with remote_project() as conn:
        conn.run(f"source {_env_path()} && python manage.py createsuperuser", pty=True)


@task
def update_requirements(c):
    """Atualiza as dependências do requirements.txt no servidor."""
    log("Atualizando dependências do Python no servidor")
    with remote_project() as conn:
        conn.run(f"source {_env_path()} && pip install -r requirements.txt")


@task
def upload_public_key(c, key_file="~/.ssh/id_rsa.pub"):
    """Envia sua chave SSH pública para o servidor remoto."""
    log("Enviando chave pública SSH para o servidor")
    conn = get_connection()
    conn.put(key_file, "/tmp/uploaded_key.pub")
    conn.run("mkdir -p ~/.ssh && cat /tmp/uploaded_key.pub >> ~/.ssh/authorized_keys && rm -f /tmp/uploaded_key.pub")
    conn.run("chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys")
    log("✔ Chave SSH autorizada com sucesso!")


@task
def login(c):
    """Abre uma sessão SSH interativa no servidor dedicado."""
    _ensure_server_config()
    c.run(f"ssh {username}@{host}", pty=True)
