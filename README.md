# 🛡️ MikroTik Backup — Backup automatizado e versionamento de RouterOS

Backup automático de roteadores **MikroTik RouterOS v6 e v7**, com versionamento das configurações no **Git** e **alertas no Telegram**.

A cada execução, o script conecta via SSH em todos os roteadores **em paralelo**. Ele gera o `.backup` (binário) e o `.rsc` (export em texto), baixa os dois via SFTP e apaga os temporários da flash. Depois faz commit somente quando a configuração mudou de verdade e manda no Telegram o diff do que foi alterado, com destaque para **firewall** e **rotas**.

> **Autor:** Leonardo Vieira — **SIXCORE** — [sixcore.com.br](https://sixcore.com.br)

---

## 📑 Sumário

- [Funcionalidades](#-funcionalidades)
- [Como funciona](#-como-funciona)
- [Requisitos](#-requisitos)
- [Instalação](#-instalação)
- [Preparando os roteadores MikroTik](#-preparando-os-roteadores-mikrotik)
- [Configuração](#️-configuração)
  - [Inventário (`routers.yaml`)](#inventário-routersyaml)
  - [Credenciais (`.env`)](#credenciais-env)
  - [Telegram](#telegram)
- [Uso](#-uso)
- [Agendamento com crontab](#-agendamento-com-crontab)
- [Consultando o histórico (auditoria)](#-consultando-o-histórico-auditoria)
- [Restaurando um backup](#-restaurando-um-backup)
- [Estrutura do projeto](#-estrutura-do-projeto)
- [Solução de problemas](#-solução-de-problemas)
- [Segurança](#-segurança)
- [Autor](#-autor)

---

## ✨ Funcionalidades

- **RouterOS v6 e v7**: trata `hide-sensitive` (v6) e `show-sensitive` (v7) automaticamente.
- **Execução paralela** com `ThreadPoolExecutor`: se um roteador falhar (timeout, autenticação, DNS, comando), os outros continuam normalmente.
- **SSH/SFTP** com `paramiko`: autenticação por chave SSH ou por senha lida de variável de ambiente.
- **Flash limpa**: os arquivos `auto_backup.backup` e `auto_export.rsc` são removidos do roteador após o download, mesmo quando ocorre erro.
- **Sem commits falsos**: a linha `# nov/30/2026 03:00:01 by RouterOS ...` é removida do `.rsc` antes de salvar.
- **Versionamento Git**: o repositório é criado automaticamente em `backups/`. Só os `.rsc` são versionados (`*.backup` fica no `.gitignore`).
- **Diff por seção**: o diff mostra em qual seção do RouterOS houve mudança (`/ip firewall filter`, `/ip route`…). As seções críticas aparecem com ⚠️.
- **Alertas no Telegram**: resumo das falhas e diff resumido das mudanças, com o diff completo anexado em `.diff`. Senhas e segredos são mascarados.
- **Proteção contra export vazio**: um `.rsc` truncado ou vazio nunca é commitado.
- **Retenção de `.backup`**: mantém os N binários mais recentes de cada roteador.
- **TOFU de host key**: a chave SSH do roteador é registrada na primeira conexão. Se ela mudar depois, a conexão é bloqueada, o que protege contra MITM.
- **Logs rotativos** em `logs/backup.log` e **exit code** que indica falha (bom para monitoramento).

## 🔄 Como funciona

```
                 ┌──────────────────────────── para cada roteador (em paralelo) ───────────────────────────┐
routers.yaml ──▶ │ SSH ─▶ /system backup save ─▶ /export file= ─▶ SFTP download ─▶ remove da flash ─▶ limpa .rsc │
   + .env        └───────────────────────────────────────────────────────────────────────────────────────────┘
                                                        │
                                                        ▼
                         backups/<roteador>/<roteador>.rsc   +   <roteador>_AAAAMMDD-HHMMSS.backup
                                                        │
                                                        ▼
                      git add *.rsc ─▶ git diff --cached ─▶ houve mudança? ─▶ commit + diff por seção
                                                        │
                                                        ▼
                                     Telegram: falhas  +  diff resumido (⚠️ firewall / rotas)
```

## 📋 Requisitos

| Item | Versão |
|---|---|
| Python | 3.9 ou superior |
| Git | 2.x |
| Sistema | Linux, macOS ou WSL (qualquer sistema com cron) |
| RouterOS | v6 (recomendado 6.43+) ou v7 |
| Roteador | serviço **SSH** habilitado e usuário com permissão `ssh, ftp, read, write, policy, test, sensitive` |

## 📦 Instalação

```bash
# 1. Clone o repositório
git clone https://github.com/leomikrotik/mikrotik-backup.git /opt/mikrotik-backup
cd /opt/mikrotik-backup

# 2. Crie e ative o ambiente virtual
python3 -m venv venv
source venv/bin/activate

# 3. Instale as dependências
pip install --upgrade pip
pip install -r requirements.txt

# 4. Crie o arquivo de credenciais a partir do modelo
cp .env.example .env
chmod 600 .env

# 5. Edite o inventário e as credenciais
nano routers.yaml
nano .env
```

Dependências instaladas (`requirements.txt`):

| Pacote | Uso |
|---|---|
| `paramiko` | Conexão SSH e transferência SFTP |
| `PyYAML` | Leitura do inventário `routers.yaml` |
| `python-dotenv` | Leitura do arquivo `.env` |
| `requests` | Envio de alertas para a API do Telegram |

## 🔧 Preparando os roteadores MikroTik

Recomendo **não** usar o usuário `admin`. Crie um usuário dedicado, só com as permissões necessárias:

```routeros
# Grupo com as permissões mínimas para backup + SFTP
/user group add name=backup policy=ssh,ftp,read,write,policy,test,sensitive,!local,!telnet,!reboot,!winbox,!password,!web,!sniff,!api,!romon

# Usuário de backup (restrinja o IP de origem ao servidor de backup)
/user add name=backup group=backup address=192.0.2.10/32 password="SenhaForteAqui"

# Garanta que o SSH esteja habilitado (e, de preferência, restrito)
/ip service set ssh disabled=no address=192.0.2.10/32
```

> A permissão `ftp` é obrigatória para o SFTP. Já `sensitive` é necessária para exportar os segredos quando `export_show_sensitive: true`.

### Autenticação por chave SSH (recomendado)

```bash
# No servidor de backup
# RouterOS v7.7+ aceita ed25519; para v6 use RSA
ssh-keygen -t ed25519 -f ~/.ssh/mikrotik_backup -N ""       # v7
ssh-keygen -t rsa -b 4096 -f ~/.ssh/mikrotik_backup_rsa -N "" # v6

# Envie a chave pública para o roteador
scp ~/.ssh/mikrotik_backup.pub backup@192.168.88.1:
```

```routeros
# No roteador
/user ssh-keys import public-key-file=mikrotik_backup.pub user=backup
```

## ⚙️ Configuração

### Inventário (`routers.yaml`)

O arquivo tem três blocos:

- `settings`: comportamento global (todos os campos são opcionais).
- `defaults`: valores herdados por todos os roteadores.
- `routers`: a lista de equipamentos.

```yaml
settings:
  max_workers: 5
  export_show_sensitive: false
  keep_binary_backups: 7
  git:
    push: false
  telegram:
    mask_secrets: true

defaults:
  port: 22
  username: backup
  ros_version: v7

routers:
  # Chave SSH
  - name: core-01
    host: 192.168.88.1
    key_file: ~/.ssh/mikrotik_backup

  # Senha (o valor fica no .env, na variável MK_PASS_BORDA01)
  - name: borda-01
    host: 10.0.0.1
    port: 2222
    password_env: MK_PASS_BORDA01
    export_show_sensitive: true

  # RouterOS v6
  - name: pppoe-01
    host: concentrador.exemplo.net
    password_env: MK_PASS_PPPOE01
    ros_version: v6
```

#### Campos de cada roteador

| Campo | Obrigatório | Descrição |
|---|---|---|
| `name` | ✅ | Nome único (letras, números, `.`, `-`, `_`). Também é o nome da pasta em `backups/`. |
| `host` | ✅ | IP ou hostname. |
| `port` | | Porta SSH (padrão `22`). |
| `username` | | Usuário SSH. |
| `key_file` | | Caminho da chave privada SSH. |
| `key_passphrase_env` | | Variável de ambiente com a passphrase da chave. |
| `password_env` | | **Nome** da variável de ambiente que guarda a senha. |
| `ros_version` | | `v6` ou `v7` (padrão `v7`). |
| `export_show_sensitive` | | Inclui senhas e segredos no `.rsc` (sobrescreve o global). |
| `export_extra_args` | | Argumentos extras para o `/export` (ex.: `terse`). |
| `backup_password_env` | | Variável com a senha para criptografar o `.backup`. |
| `backup_dont_encrypt` | | `true` adiciona `dont-encrypt=yes`. Use `false` no RouterOS < 6.43. |
| `ssh_legacy_rsa` | | Força assinatura `ssh-rsa` (SHA-1). Padrão: `true` no v6 com chave. |
| `enabled` | | `false` ignora o roteador. |

> Se o roteador não tiver `key_file` nem `password_env`, o script usa a variável `MIKROTIK_DEFAULT_PASSWORD`.

#### Configurações globais (`settings`)

| Chave | Padrão | Descrição |
|---|---|---|
| `backup_dir` | `backups` | Pasta dos backups (vira repositório Git). |
| `log_file` | `logs/backup.log` | Log rotativo (5 MB × 5 arquivos). |
| `max_workers` | `5` | Roteadores processados em paralelo. |
| `ssh_timeout` | `20` | Timeout de conexão/autenticação (s). |
| `command_timeout` | `180` | Timeout por comando RouterOS (s). |
| `file_wait_timeout` | `90` | Tempo máximo esperando o arquivo aparecer na flash (s). |
| `remote_backup_name` / `remote_export_name` | `auto_backup` / `auto_export` | Nomes temporários no roteador. |
| `export_show_sensitive` | `false` | Padrão global para exportar segredos. |
| `keep_binary_backups` | `7` | Quantos `.backup` manter por roteador (`0` = todos). |
| `host_key_policy` | `auto-add` | `auto-add` (TOFU), `reject` ou `warning`. |
| `critical_sections` | firewall, rotas, ipsec… | Seções destacadas com ⚠️ no alerta. |
| `diff_max_lines` | `40` | Linhas de diff por roteador na mensagem do Telegram. |
| `git.push` | `false` | Faz `git push` após cada commit. |
| `telegram.notify_on_success` | `false` | Envia "tudo OK" mesmo quando nada mudou. |
| `telegram.send_full_diff_file` | `true` | Anexa o diff completo como arquivo. |
| `telegram.mask_secrets` | `true` | Troca `password=`, `secret=` etc. por `******`. |

#### Sobre `show-sensitive` / `hide-sensitive`

| Versão | Padrão do RouterOS | `export_show_sensitive: false` | `export_show_sensitive: true` |
|---|---|---|---|
| v6 | mostra segredos | adiciona `hide-sensitive` | nada é adicionado |
| v7 | oculta segredos | nada é adicionado | adiciona `show-sensitive` |

### Credenciais (`.env`)

```dotenv
TELEGRAM_BOT_TOKEN=123456789:AAAbbbCCC...
TELEGRAM_CHAT_ID=-1001234567890
# TELEGRAM_THREAD_ID=42          # opcional: tópico de grupo

MK_PASS_BORDA01=senha-do-borda01
MK_PASS_PPPOE01=senha-do-pppoe01
# MIKROTIK_DEFAULT_PASSWORD=     # senha padrão para quem não define outra
```

As variáveis também podem vir do ambiente do sistema (ex.: systemd, Docker). Quando a variável já existe no sistema, o valor do `.env` **não** a sobrescreve.

### Telegram

1. No Telegram, fale com o [@BotFather](https://t.me/BotFather), envie `/newbot` e copie o **token**.
2. Adicione o bot ao grupo (ou mande uma mensagem direta para ele).
3. Descubra o **chat_id**:
   ```bash
   curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates" | python3 -m json.tool | grep -A2 '"chat"'
   ```
4. Preencha `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID` no `.env` e teste:
   ```bash
   ./venv/bin/python backup_mikrotik.py --test-telegram
   ```

**Exemplo de alerta de alteração:**

```
📝 Configuração alterada — commit 9f745b7

📍 core-01 (+2 / -1) ⚠️
⚠️ /ip firewall filter
  +add action=drop chain=forward src-address=203.0.113.66
/system identity
  -set name=core-01
  +set name=core-01-sp
```

**Exemplo de alerta de falha:**

```
🚨 Backup MikroTik — 1 falha(s)
🖥 srv-backup · ✅ 9 OK · ❌ 1 falha(s)

❌ pppoe-01 (10.0.0.5)
   falha de autenticação: Authentication failed.
```

## 🚀 Uso

```bash
cd /opt/mikrotik-backup
source venv/bin/activate

# Backup de todos os roteadores habilitados
python backup_mikrotik.py

# Lista o inventário (útil para conferir o YAML)
python backup_mikrotik.py --list

# Apenas alguns roteadores
python backup_mikrotik.py --only core-01 borda-01

# Sem Git e sem Telegram (teste de conectividade/backup)
python backup_mikrotik.py --no-git --no-notify -v

# Usar outro inventário / outro .env
python backup_mikrotik.py -c /etc/mikrotik/routers.yaml -e /etc/mikrotik/.env
```

| Opção | Descrição |
|---|---|
| `-c, --config` | Caminho do inventário (padrão `routers.yaml`). |
| `-e, --env-file` | Caminho do `.env` (padrão `.env`). |
| `-o, --only NOME…` | Executa somente os roteadores informados. |
| `--no-git` | Não versiona. |
| `--no-notify` | Não envia alertas. |
| `--list` | Lista o inventário e sai. |
| `--test-telegram` | Envia uma mensagem de teste e sai. |
| `-v, --verbose` | Log em nível DEBUG. |
| `--version` | Mostra a versão. |

**Códigos de saída:** `0` = tudo OK · `1` = um ou mais roteadores falharam (ou o Git falhou) · `2` = erro de configuração.

## ⏰ Agendamento com crontab

Abra o crontab do usuário que vai executar os backups:

```bash
crontab -e
```

Backup diário às 03:00:

```cron
0 3 * * * cd /opt/mikrotik-backup && ./venv/bin/python backup_mikrotik.py >> logs/cron.log 2>&1
```

Outros exemplos:

```cron
# A cada 6 horas
0 */6 * * * cd /opt/mikrotik-backup && ./venv/bin/python backup_mikrotik.py >> logs/cron.log 2>&1

# De hora em hora, só os roteadores de borda
0 * * * * cd /opt/mikrotik-backup && ./venv/bin/python backup_mikrotik.py --only borda-01 borda-02 >> logs/cron.log 2>&1
```

> 💡 Use sempre o Python do `venv` (`./venv/bin/python`). Assim não é preciso ativar o ambiente no cron. Antes de agendar, rode o comando uma vez manualmente para aceitar as host keys e validar as credenciais.

## 🔍 Consultando o histórico (auditoria)

A pasta `backups/` é um repositório Git comum:

```bash
cd /opt/mikrotik-backup/backups

# Linha do tempo das mudanças
git log --oneline

# Histórico de um roteador específico
git log -p -- core-01/core-01.rsc

# O que mudou no último backup
git show HEAD

# Quem alterou o firewall? Diferença entre duas datas
git diff 'HEAD@{7 days ago}' HEAD -- core-01/core-01.rsc

# Procurar quando uma regra apareceu
git log -S "src-address=203.0.113.66" --oneline
```

O `.gitattributes` faz o cabeçalho de cada bloco do diff mostrar a seção RouterOS correspondente:

```diff
@@ -3,0 +4 @@ /ip firewall filter
+add action=drop chain=forward src-address=203.0.113.66
```

Para manter uma cópia fora do servidor, configure um remoto privado e habilite `git.push: true`:

```bash
cd backups
git remote add origin git@github.com:SEU-USUARIO/mikrotik-configs-privado.git
git push -u origin HEAD
```

> ⚠️ Se `export_show_sensitive: true`, os `.rsc` contêm senhas. Use apenas repositórios **privados** e com acesso restrito.

## ♻️ Restaurando um backup

**`.backup` (mesmo equipamento/modelo, restauração completa):**

```bash
scp backups/core-01/core-01_20261130-030001.backup backup@192.168.88.1:
```
```routeros
/system backup load name=core-01_20261130-030001.backup
```

**`.rsc` (texto, permite revisar e aplicar trechos; serve também para outro hardware):**

```bash
# Versão de uma data específica
git -C backups show HEAD~3:core-01/core-01.rsc > core-01-restore.rsc
scp core-01-restore.rsc admin@192.168.88.1:
```
```routeros
/import file-name=core-01-restore.rsc
```

> Revise o `.rsc` antes de importar, principalmente interfaces e endereços MAC, quando o hardware for diferente.

## 🗂 Estrutura do projeto

```
mikrotik-backup/
├── backup_mikrotik.py     # Script principal
├── routers.yaml           # Inventário de roteadores
├── .env.example           # Modelo de credenciais (copie para .env)
├── requirements.txt       # Dependências Python
├── README.md
├── .gitignore             # Ignora .env, venv/, backups/, logs/, known_hosts
├── known_hosts            # (gerado) host keys aceitas — TOFU
├── logs/
│   └── backup.log         # (gerado) log rotativo
└── backups/               # (gerado) repositório Git das configurações
    ├── .gitignore         # *.backup
    ├── .gitattributes     # *.rsc diff=routeros
    ├── core-01/
    │   ├── core-01.rsc                      # versionado
    │   └── core-01_20261130-030001.backup   # não versionado (retenção local)
    └── borda-01/
        └── ...
```

## 🩺 Solução de problemas

| Sintoma | Causa provável / solução |
|---|---|
| `falha de autenticação` | Usuário/senha incorretos, variável `password_env` com outro nome no `.env`, ou chave não importada em `/user ssh-keys`. No RouterOS v6 com chave RSA, mantenha `ssh_legacy_rsa: true`. |
| `timeout` | Firewall bloqueando a porta SSH, `address=` em `/ip service ssh` ou `/user` sem o IP do servidor, ou link lento (aumente `ssh_timeout`). |
| `conexão recusada/inalcançável` | Serviço SSH desabilitado, porta errada ou host fora do ar. |
| `host key divergente (possível MITM)` | A chave do roteador mudou (troca de equipamento, reset ou ataque). Se a mudança for legítima, remova a linha do host em `known_hosts`. |
| `erro no comando RouterOS: expected end of command` | Parâmetro não suportado pela versão, por exemplo `dont-encrypt` no RouterOS < 6.43. Use `backup_dont_encrypt: false` ou corrija `ros_version`. |
| `not enough permissions` | Falta permissão no grupo do usuário (`policy`, `sensitive`, `ftp`, `write`…). |
| `arquivo não gerado` | Pouco espaço na flash ou equipamento lento. Confira `/system resource print` e aumente `file_wait_timeout`. Arquivos em `flash/` são detectados automaticamente. |
| Commit todo dia sem mudança real | Alguma linha volátil ainda está no export (ex.: script ou comentário com data). Mova o dado para fora da configuração ou abra uma issue. |
| Nenhum alerta no Telegram | Rode `--test-telegram`. Verifique o token, o chat_id e se o bot foi adicionado ao grupo. |
| Aviso `NotOpenSSLWarning` no macOS | É só um aviso do `urllib3` com o Python do sistema e não afeta o funcionamento. |

Para depurar um roteador específico:

```bash
./venv/bin/python backup_mikrotik.py --only core-01 --no-git --no-notify -v
```

## 🔐 Segurança

- Senhas **nunca** ficam no `routers.yaml`. Use variáveis de ambiente (`.env` com `chmod 600`).
- Prefira **chaves SSH** e um **usuário dedicado** com permissões mínimas e restrição de IP de origem.
- O `.gitignore` do projeto impede o versionamento do `.env`, de `known_hosts` e da pasta `backups/`.
- Os arquivos `.backup` não vão para o Git. Se precisar, criptografe-os com `backup_password_env`.
- Os alertas do Telegram mascaram `password=`, `secret=`, `pre-shared-key=`, `private-key=` etc. (`telegram.mask_secrets: true`).
- Com `host_key_policy: auto-add` (TOFU), qualquer troca posterior da chave SSH bloqueia a conexão. Para ambientes mais rígidos, popule o `known_hosts` manualmente e use `reject`.

## 👤 Autor

**Leonardo Vieira** — **SIXCORE**
🌐 [sixcore.com.br](https://sixcore.com.br)

Contribuições são bem-vindas: abra uma *issue* ou envie um *pull request*.
