

import subprocess
import sys
import os
import signal

COLETOR_GERAL = r'''from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import os
from statistics import mean
import time
import threading
import io
from queue import Queue



import mysql.connector as mysql
from mysql.connector import Error as MySQLError
import psutil
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


# CONFIGURAÇÃO DO BANCO — preencha com os dados do seu ambiente.
# Use o IP/nome do servidor MySQL; 127.0.0.1 só funciona se o MySQL
# estiver instalado nesta mesma máquina.
DB_CONFIG = {
    "host": "127.0.0.1",
    "port": 3306,
    "user": "root",
    "password": "root",
    "database": "optikus",
}

# Deve corresponder exatamente ao equipamento.numero_serie no banco.
# Configure um número de série diferente em cada servidor.
NUMERO_SERIE = "LEGADO-SRV-1"

INTERVALO_RELATORIO = 120
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID", "C0CMBTJ4P1R")

INTERVALO_SEGUNDOS = 60
TIPOS_METRICAS = ("CPU", "Memoria", "Disco")
CENTESIMO = Decimal("0.01")

CAMINHO_DISCO = (
    os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/"
)


def coletar_metricas():
  cpu = psutil.cpu_percent(interval=INTERVALO_SEGUNDOS)
  memoria = psutil.virtual_memory().percent
  disco = psutil.disk_usage(CAMINHO_DISCO).percent

  return {
      "CPU": Decimal(str(cpu)).quantize(CENTESIMO, rounding=ROUND_HALF_UP),
      "Memoria": Decimal(str(memoria)).quantize(
          CENTESIMO, rounding=ROUND_HALF_UP
      ),
      "Disco": Decimal(str(disco)).quantize(CENTESIMO, rounding=ROUND_HALF_UP),
  }


def buscar_capturas_com_parametros_ativos(cursor, valores):
  cursor.execute(
      """
        SELECT
            componente.id AS id_componente,
            tipo_componente.nome AS tipo,
            parametro_limite.id AS id_parametro,
            parametro_limite.valor_minimo,
            parametro_limite.valor_maximo,
            parametro_limite.criticidade
        FROM servidor
        JOIN equipamento
            ON equipamento.id = servidor.id_equipamento
        JOIN componente
            ON componente.id_servidor = servidor.id
            AND componente.status = 'ATIVO'
        JOIN tipo_componente
            ON tipo_componente.id = componente.id_tipo
        JOIN parametro_limite
            ON parametro_limite.id_componente = componente.id
            AND parametro_limite.ativo = 1
        WHERE equipamento.numero_serie = %s
            AND tipo_componente.nome IN ('CPU', 'Memoria', 'Disco')
        ORDER BY tipo_componente.nome, parametro_limite.valor_minimo
        """,
      (NUMERO_SERIE,),
  )

  componentes = {}

  for linha in cursor.fetchall():
    tipo = linha["tipo"]
    id_componente = int(linha["id_componente"])
    componente = componentes.get(tipo)

    if componente is None:
      componente = {"id": id_componente, "faixas": []}
      componentes[tipo] = componente
    elif componente["id"] != id_componente:
      raise RuntimeError(
          "Há mais de um componente ativo do tipo "
          + tipo
          + " para o número de série "
          + NUMERO_SERIE
      )

    componente["faixas"].append({
        "id_parametro": int(linha["id_parametro"]),
        "minimo": Decimal(str(linha["valor_minimo"])),
        "maximo": Decimal(str(linha["valor_maximo"])),
        "criticidade": linha["criticidade"],
    })

  ausentes = [tipo for tipo in TIPOS_METRICAS if tipo not in componentes]
  if ausentes:
    raise RuntimeError(
        "Sem componente ou limite ativo para: "
        + ", ".join(ausentes)
        + ". Confira o servidor e os limites cadastrados no banco."
    )

  capturas = []

  for tipo in TIPOS_METRICAS:
    componente = componentes[tipo]
    valor = valores[tipo]

    faixas_correspondentes = [
        faixa
        for faixa in componente["faixas"]
        if faixa["minimo"] <= valor <= faixa["maximo"]
    ]

    if len(faixas_correspondentes) != 1:
      raise RuntimeError(
          "O valor de "
          + tipo
          + " ("
          + str(valor)
          + "%) não corresponde a exatamente um limite ativo."
      )

    faixa = faixas_correspondentes[0]
    capturas.append((
        valor,
        componente["id"],
        faixa["id_parametro"],
        tipo,
        faixa["criticidade"],
    ))

  return capturas


def salvar_capturas(valores):
  conexao = mysql.connect(**DB_CONFIG)
  cursor = None

  try:
    cursor = conexao.cursor(dictionary=True)
    capturas = buscar_capturas_com_parametros_ativos(cursor, valores)
    momento = datetime.now()

    cursor.executemany(
        """
            INSERT INTO captura (valor, id_componente, parametroId, criado_em)
            VALUES (%s, %s, %s, %s)
            """,
        [
            (valor, id_componente, id_parametro, momento)
            for valor, id_componente, id_parametro, _, _ in capturas
        ],
    )

    conexao.commit()
    return capturas, momento

  except Exception:
    conexao.rollback()
    raise

  finally:
    if cursor is not None:
      cursor.close()
    conexao.close()


def gerar_relatorio(historico):
  if not historico:
    print("Nenhuma captura realizada para gerar relatório.")
    return None, None

  nome_arquivo = f"relatorio_{NUMERO_SERIE}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
  arquivo = io.BytesIO()

  pdf = SimpleDocTemplate(arquivo)
  estilos = getSampleStyleSheet()
  conteudo = []

  def adicionar(texto, estilo="Normal"):
    conteudo.append(Paragraph(texto, estilos[estilo]))
    conteudo.append(Spacer(1, 12))

  adicionar(f"RELATÓRIO DE MONITORAMENTO - {NUMERO_SERIE}", "Title")

  adicionar("1. Período de monitoramento", "Heading2")
  adicionar(f"Início: {historico[0]['horario']}")
  adicionar(f"Última captura: {historico[-1]['horario']}")
  adicionar(f"Total de ciclos: {len(historico)}")

  componentes_nomes = {
      "CPU": "CPU",
      "Memoria": "Memória (RAM)",
      "Disco": "Disco",
  }

  adicionar("2. Estatísticas dos componentes", "Heading2")

  tabela_dados = [["Componente", "Mínimo", "Máximo", "Média", "Status no Pico"]]

  medias = {}
  componentes_risco = []

  for chave, nome_exibicao in componentes_nomes.items():
    valores = [c[chave]["valor"] for c in historico]

    minimo = min(valores)
    maximo = max(valores)
    media = mean(valores)
    medias[nome_exibicao] = media

    # Encontra o registro de maior valor para pegar o horário e a criticidade do banco
    pico = max(historico, key=lambda c: c[chave]["valor"])
    status_pico = pico[chave]["criticidade"]

    if status_pico.upper() != "NORMAL":
      componentes_risco.append((nome_exibicao, status_pico))

    tabela_dados.append([
        nome_exibicao,
        f"{minimo:.2f}%",
        f"{maximo:.2f}%",
        f"{media:.2f}%",
        status_pico,
    ])

    adicionar(
        f"{nome_exibicao}: maior captura registrada em {pico['horario']}"
    )

  tabela = Table(tabela_dados)
  tabela.setStyle(
      TableStyle([
          ("BACKGROUND", (0, 0), (-1, 0), colors.darkblue),
          ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
          ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
          ("PADDING", (0, 0), (-1, -1), 8),
      ])
  )

  conteudo.append(tabela)
  conteudo.append(Spacer(1, 20))

  adicionar("3. Distribuição dos status", "Heading2")

  for chave, nome_exibicao in componentes_nomes.items():
    contagem = Counter(c[chave]["criticidade"].upper() for c in historico)
    # Exibe as contagens padrão e quaisquer outras criticidades cadastradas no banco
    status_unicos = list(
        dict.fromkeys(["NORMAL", "ALERTA", "CRÍTICO", *contagem.keys()])
    )
    resumo_status = " | ".join(f"{st}: {contagem[st]}" for st in status_unicos)
    adicionar(f"{nome_exibicao}: {resumo_status}")

  adicionar("4. Análise dos componentes", "Heading2")

  saudavel = min(medias, key=medias.get)
  adicionar(
      "Componente com menor utilização média: "
      f"{saudavel} ({medias[saudavel]:.2f}%)."
  )

  if componentes_risco:
    for nome_exibicao, status in componentes_risco:
      adicionar(f"Componente em risco: {nome_exibicao} - {status}")
  else:
    adicionar(
        "Nenhum componente atingiu níveis fora de NORMAL durante o"
        " monitoramento."
    )

  adicionar("5. Conclusão", "Heading2")
  adicionar(
      "A análise considera os percentuais de utilização de CPU, Memória e"
      " Disco coletados no servidor. As criticidades exibidas refletem"
      " diretamente as faixas de parâmetros ativos cadastradas no banco de"
      " dados para cada componente."
  )

  pdf.build(conteudo)
  arquivo.seek(0)
  print("Relatório gerado temporariamente na memória.")
  return arquivo, nome_arquivo



def enviar_relatorio_slack(arquivo, nome_arquivo):
  if not SLACK_BOT_TOKEN or not SLACK_CHANNEL_ID:
    raise RuntimeError("Configure SLACK_BOT_TOKEN e SLACK_CHANNEL_ID.")

  from slack_sdk import WebClient
  cliente = WebClient(token=SLACK_BOT_TOKEN, timeout=30)

  arquivo.seek(0)

  cliente.files_upload_v2(
      channel=SLACK_CHANNEL_ID,
      file=arquivo,
      filename=nome_arquivo,
      title=nome_arquivo,
      initial_comment=f"Relatório de monitoramento - {NUMERO_SERIE}",
  )

  print("Relatório enviado ao Slack.")


def processar_relatorios(fila):
  while True:
    historico = fila.get()
    arquivo = None

    try:
      if historico is None:
        return  

      arquivo, nome_arquivo = gerar_relatorio(historico)

      if arquivo:
        enviar_relatorio_slack(arquivo, nome_arquivo)

    except Exception as erro:
      print(f"Erro no relatório ou envio ao Slack: {erro}")

    finally:
      if arquivo is not None:
        arquivo.close()

      fila.task_done()


def agendar_relatorios(parar, trava, janela, fila):
  proximo = time.monotonic() + INTERVALO_RELATORIO
  while not parar.wait(max(0, proximo - time.monotonic())):
    with trava:
      lote = janela[:]
      janela.clear()
    if lote:
      fila.put(lote)
    else:
      print("Período sem capturas salvas; relatório não gerado.")
    proximo += INTERVALO_RELATORIO


def main():
  print(
      "Coletor iniciado para "
      + NUMERO_SERIE
      + ". Pressione Ctrl+C para encerrar e gerar o relatório."
  )

  historico_capturas = []
  janela = []
  trava = threading.Lock()
  parar = threading.Event()
  fila = Queue()
  trabalhador = threading.Thread(target=processar_relatorios, args=(fila,))
  agendador = threading.Thread(
      target=agendar_relatorios, args=(parar, trava, janela, fila)
  )
  trabalhador.start()
  agendador.start()

  while True:
    try:
      valores = coletar_metricas()
      capturas, momento = salvar_capturas(valores)

      horario_str = momento.strftime("%d/%m/%Y %H:%M:%S")
      registro_ciclo = {"horario": horario_str}

      print(
          "\n[" + momento.strftime("%Y-%m-%d %H:%M:%S") + "] Captura salva:"
      )

      for valor, _, _, tipo, criticidade in capturas:
        print("  - " + tipo + ": " + str(valor) + "% [" + criticidade + "]")
        registro_ciclo[tipo] = {
            "valor": float(valor),
            "criticidade": criticidade,
        }

      historico_capturas.append(registro_ciclo)
      with trava:
        janela.append(registro_ciclo)

    except KeyboardInterrupt:
      print("\nMonitoramento encerrado pelo usuário.")
      parar.set()
      agendador.join()
      if historico_capturas:
        fila.put(historico_capturas[:])
      fila.put(None)
      trabalhador.join()
      break

    except (
        MySQLError,
        psutil.Error,
        OSError,
        RuntimeError,
        ValueError,
    ) as erro:
      print("Erro ao coletar ou salvar métricas: " + str(erro))
      time.sleep(5)


if __name__ == "__main__":
  main()'''

COLETOR_CPU = r'''from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import io
import os
import platform
from queue import Queue
from statistics import mean
import subprocess
import threading
import time
from xml.sax.saxutils import escape

import mysql.connector as mysql
from mysql.connector import Error as MySQLError
import psutil as p
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


# CONFIGURAÇÃO DO BANCO — preencha com os dados do seu ambiente.
DB_CONFIG = {
    "host": os.environ.get("DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("DB_PORT", "3306")),
    "user": os.environ.get("DB_USER", "root"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "database": os.environ.get("DB_DATABASE", "optikus"),
}

# Deve corresponder exatamente ao equipamento.numero_serie no banco.
NUMERO_SERIE = os.environ.get("NUMERO_SERIE", "LEGADO-SRV-1")

INTERVALO_SEGUNDOS = 10
JANELA_AMOSTRAGEM = 1.0
INTERVALO_RELATORIO = 20
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID", "C0CMBTJ4P1R")

LIMITE_PROCESSOS = 5
LIMITE_CAPTURAS_CONSECUTIVAS = 5
LIMIAR_NUCLEO_ALTO = Decimal("80.00")
CENTESIMO = Decimal("0.01")
NUM_CPUS_LOGICOS = p.cpu_count(logical=True) or 1
NUM_CPUS_FISICOS = p.cpu_count(logical=False) or NUM_CPUS_LOGICOS
CRITICIDADES_RISCO = {
    "ALTO",
    "CRITICO",
    "CRÍTICO",
    "CRITICA",
    "CRÍTICA",
    "CRITICA / INVESTIGAR",
    "CRÍTICA / INVESTIGAR",
    "ALERTA",
    "ALERTA / MONITORAR",
    "OFFLINE",
}


def arredondar(valor):
    return Decimal(str(valor)).quantize(CENTESIMO, rounding=ROUND_HALF_UP)


def limitar_pct(valor):
    return arredondar(max(0.0, min(100.0, float(valor))))


def obter_info_hardware():
    modelo, max_mhz = None, None
    if os.name == "nt":
        try:
            cmd = [
                "powershell", "-NoProfile", "-Command",
                "$c=Get-CimInstance Win32_Processor|Select -First 1 Name,MaxClockSpeed;"
                "if($c){Write-Output ($c.Name+'|'+$c.MaxClockSpeed)}",
            ]
            saida = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
            if "|" in saida:
                nome, clock = saida.split("|", 1)
                modelo = nome.strip() or None
                if clock.strip():
                    val = arredondar(clock.strip().replace(",", "."))
                    if val > 0:
                        max_mhz = val
        except (subprocess.SubprocessError, ValueError, OSError):
            pass

    if not modelo:
        modelo = platform.processor() or "Processador não identificado"
    if max_mhz is None:
        try:
            freq = p.cpu_freq()
            if freq and freq.max and freq.max > 0:
                max_mhz = arredondar(freq.max)
        except (p.Error, AttributeError):
            pass

    max_ghz = arredondar(max_mhz / Decimal("1000")) if max_mhz else None
    env_base = os.environ.get("CLOCK_BASE_GHZ", "").strip()
    if env_base:
        try:
            base_ghz = arredondar(env_base.replace(",", "."))
        except (ValueError, ArithmeticError):
            base_ghz = None
    else:
        base_ghz = None

    if base_ghz is None and max_ghz is not None:

        base_ghz = arredondar(max_ghz * Decimal("0.70")) if max_ghz >= Decimal("4.00") else max_ghz

    return {
        "modelo": modelo,
        "fisicos": NUM_CPUS_FISICOS,
        "logicos": NUM_CPUS_LOGICOS,
        "base_ghz": base_ghz,
        "max_ghz": max_ghz,
    }


def obter_nucleo(proc):
    if hasattr(proc, "cpu_num"):
        try:
            n = proc.cpu_num()
            if n is not None and n >= 0:
                return f"C{n:02d}"
        except (p.NoSuchProcess, p.AccessDenied, AttributeError):
            pass
    return f"C{proc.pid % NUM_CPUS_LOGICOS:02d}"


def classificar_uso_cpu(uso_cpu, capturas_zero=0, capturas_criticas=0):
    uso = float(uso_cpu)
    if uso <= 0.0 and capturas_zero > LIMITE_CAPTURAS_CONSECUTIVAS:
        return "OFFLINE"
    if uso <= 50.0:
        return "NORMAL"
    if uso <= 80.0:
        return "ALERTA / MONITORAR"
    if capturas_criticas > LIMITE_CAPTURAS_CONSECUTIVAS:
        return "CRITICA"
    return "CRITICA / INVESTIGAR"


def classificar_nucleos_alta(nucleos_alta, total_nucleos):

    if not total_nucleos or total_nucleos <= 0:
        return "BAIXO", Decimal("0.00")

    pct = limitar_pct((Decimal(nucleos_alta) / Decimal(total_nucleos)) * Decimal("100"))
    if pct >= Decimal("50.00"):
        return "CRITICO", pct
    if pct > Decimal("25.00"):
        return "ALERTA", pct
    return "BAIXO", pct


def avaliar_condicao(uso_cpu, freq_ghz, freq_max_ghz, freq_base_ghz=None, status_cpu=None):
    if status_cpu == "OFFLINE":
        return "Servidor Offline - Sem resposta de CPU", "Mais de 5 capturas consecutivas em 0%", "OFFLINE"

    if freq_ghz is None:
        return "Frequência indisponível", "Sem leitura de clock", "NORMAL"

    freq = float(freq_ghz)
    uso = float(uso_cpu)
    if freq_base_ghz and float(freq_base_ghz) > 0:
        clock_base = float(freq_base_ghz)
    elif freq_max_ghz and float(freq_max_ghz) >= 4.0:
        clock_base = float(freq_max_ghz) * 0.70
    elif freq_max_ghz and float(freq_max_ghz) > 0:
        clock_base = float(freq_max_ghz)
    else:
        clock_base = 3.20

    clock_boost = float(freq_max_ghz) if (freq_max_ghz and float(freq_max_ghz) > clock_base) else clock_base * 1.35

    limiar_freq_baixa = clock_base * 0.70
    freq_baixa = freq < limiar_freq_baixa
    freq_moderada = limiar_freq_baixa <= freq <= clock_base
    freq_alta = freq > clock_base
    freq_presa_max = freq >= clock_boost * 0.95

    cpu_carga_elevada = uso > 50.0
    cpu_critica = uso > 80.0
    cpu_repouso = uso <= 30.0

    if cpu_carga_elevada and freq < clock_base:
        if freq_baixa or cpu_critica:
            return "Possível Limitação - Investigar", "Investigação a critério do analista", "CRITICO"
        return "Demanda elevada com frequência média", "Frequência intermediária", "ALERTA"

    if cpu_carga_elevada and freq_alta:
        return (
            "CPU sob demanda elevada, mas operando em frequência alta",
            "Demanda e frequência elevadas",
            "ALERTA" if cpu_critica else "NORMAL",
        )

    if not cpu_carga_elevada and freq_baixa:
        return "Baixa Demanda - Operando em Baixa frequência", "Demanda e frequência baixas", "NORMAL"

    if not cpu_carga_elevada and freq_alta:
        criticidade = "ALERTA" if (cpu_repouso and freq_presa_max) else "NORMAL"
        return (
            "Frequência elevada com baixa demanda — comportamento possivelmente normal.",
            "Frequência alta e demanda baixa",
            criticidade,
        )

    if freq_moderada:
        return "Demanda normal com frequência intermediária", "Operação intermediária", "NORMAL"

    return "Demanda normal com frequência intermediária", "Operação intermediária", "NORMAL"


def coletar_metricas(hardware, estado_streaks=None):
    if estado_streaks is None:
        estado_streaks = {"zero": 0, "critico": 0}

    processos = []
    p.cpu_percent(interval=None)
    p.cpu_percent(interval=None, percpu=True)

    for proc in p.process_iter(["pid", "name"]):
        try:
            nome = proc.info.get("name") or f"pid_{proc.pid}"
            if proc.pid == 0 or nome.lower() == "system idle process":
                continue
            proc.cpu_percent(interval=None)
            processos.append((proc, nome))
        except (p.NoSuchProcess, p.AccessDenied):
            continue

    time.sleep(JANELA_AMOSTRAGEM)

    cpu_geral = limitar_pct(p.cpu_percent(interval=None))
    if cpu_geral <= Decimal("0.00"):
        estado_streaks["zero"] = estado_streaks.get("zero", 0) + 1
    else:
        estado_streaks["zero"] = 0

    if cpu_geral > Decimal("80.00"):
        estado_streaks["critico"] = estado_streaks.get("critico", 0) + 1
    else:
        estado_streaks["critico"] = 0

    cpu_discretizacao = classificar_uso_cpu(
        cpu_geral, estado_streaks["zero"], estado_streaks["critico"]
    )

    uso_nucleos = {
        f"C{i:02d}": limitar_pct(v)
        for i, v in enumerate(p.cpu_percent(interval=None, percpu=True))
    }
    nucleos_alta = sum(1 for v in uso_nucleos.values() if v >= LIMIAR_NUCLEO_ALTO)
    total_nucleos = len(uso_nucleos) or hardware["logicos"]
    nucleos_alta_crit, nucleos_alta_pct = classificar_nucleos_alta(nucleos_alta, total_nucleos)
    pico_nucleo = max(uso_nucleos.items(), key=lambda x: x[1]) if uso_nucleos else ("N/D", Decimal("0.00"))

    freq_ghz, freq_pct = None, None
    try:
        f = p.cpu_freq()
        if f and f.current and f.current > 0:
            freq_ghz = arredondar(Decimal(str(f.current)) / Decimal("1000"))
            max_ref = hardware["max_ghz"] or (arredondar(Decimal(str(f.max)) / Decimal("1000")) if f.max else None)
            if max_ref and max_ref > 0:
                freq_pct = limitar_pct((freq_ghz / max_ref) * Decimal("100"))
    except (p.Error, AttributeError):
        pass

    ranking = []
    for proc, nome in processos:
        try:
            uso = limitar_pct(proc.cpu_percent(interval=None) / NUM_CPUS_LOGICOS)
            ranking.append({"pid": proc.pid, "processo": nome, "uso": uso, "nucleo": obter_nucleo(proc)})
        except (p.NoSuchProcess, p.AccessDenied):
            continue

    ranking.sort(key=lambda item: item["uso"], reverse=True)
    top = ranking[:LIMITE_PROCESSOS]

    condicao_msg, condicao_sub, condicao_crit = avaliar_condicao(
        cpu_geral, freq_ghz, hardware["max_ghz"], hardware.get("base_ghz"), status_cpu=cpu_discretizacao
    )

    return {
        "cpu_geral": cpu_geral,
        "cpu_discretizacao": cpu_discretizacao,
        "capturas_zero_consecutivas": estado_streaks["zero"],
        "capturas_criticas_consecutivas": estado_streaks["critico"],
        "uso_nucleos": uso_nucleos,
        "nucleos_alta": nucleos_alta,
        "nucleos_alta_pct": nucleos_alta_pct,
        "nucleos_alta_criticidade": nucleos_alta_crit,
        "pico_nucleo": pico_nucleo,
        "freq_ghz": freq_ghz,
        "freq_base_ghz": hardware.get("base_ghz"),
        "freq_max_ghz": hardware["max_ghz"],
        "freq_pct": freq_pct,
        "condicao": condicao_msg,
        "condicao_subtitulo": condicao_sub,
        "condicao_criticidade": condicao_crit,
        "total_processos": len(p.pids()),
        "processos": top,
    }


def buscar_capturas_com_parametros_ativos(cursor, dados, hardware=None):
    cursor.execute(
        """
        SELECT
            componente.id AS id_componente,
            componente.nome AS nome_componente,
            tipo_componente.nome AS tipo_nome,
            parametro_limite.id AS id_parametro,
            parametro_limite.valor_minimo,
            parametro_limite.valor_maximo,
            parametro_limite.criticidade
        FROM servidor
        JOIN equipamento ON equipamento.id = servidor.id_equipamento
        JOIN componente ON componente.id_servidor = servidor.id AND componente.status = 'ATIVO'
        JOIN tipo_componente ON tipo_componente.id = componente.id_tipo
        JOIN parametro_limite ON parametro_limite.id_componente = componente.id AND parametro_limite.ativo = 1
        WHERE equipamento.numero_serie = %s
            AND tipo_componente.nome IN ('CPU', 'CPU_DETALHADA')
        ORDER BY componente.id, parametro_limite.valor_minimo
        """,
        (NUMERO_SERIE,),
    )

    componentes = {}
    for linha in cursor.fetchall():
        cid = int(linha["id_componente"])
        comp = componentes.setdefault(
            cid,
            {"id": cid, "nome": linha["nome_componente"], "tipo": linha["tipo_nome"], "faixas": []},
        )
        comp["faixas"].append({
            "id_parametro": int(linha["id_parametro"]),
            "minimo": Decimal(str(linha["valor_minimo"])),
            "maximo": Decimal(str(linha["valor_maximo"])),
            "criticidade": linha["criticidade"],
        })

    if not componentes:
        raise RuntimeError(f"Sem componente CPU ou limite ativo para {NUMERO_SERIE}.")

    mapa = {
        "processador": dados["cpu_geral"],
        "núcleos em alta": arredondar(dados["nucleos_alta"]),
        "nucleos em alta": arredondar(dados["nucleos_alta"]),
        "percentual núcleos em alta": dados["nucleos_alta_pct"],
        "percentual nucleos em alta": dados["nucleos_alta_pct"],
        "processos ativos": arredondar(dados["total_processos"]),
    }
    if dados["freq_ghz"] is not None:
        mapa["frequência cpu"] = mapa["frequencia cpu"] = dados["freq_ghz"]
    if dados["freq_pct"] is not None:
        mapa["uso de frequência"] = mapa["uso de frequencia"] = dados["freq_pct"]
    for nucleo, val in dados["uso_nucleos"].items():
        mapa[f"núcleo {nucleo.lower()}"] = mapa[f"nucleo {nucleo.lower()}"] = val

    top_procs = dados.get("processos", [])
    mapa_meta = {}
    if hardware:
        mapa_meta["processador"] = (
            hardware["modelo"][:80],
            f"{hardware['fisicos']}F/{hardware['logicos']}L",
            hardware["max_ghz"],
        )
        mapa_meta["frequência cpu"] = mapa_meta["frequencia cpu"] = (
            None,
            None,
            hardware["max_ghz"],
        )
        mapa_meta["núcleos em alta"] = mapa_meta["nucleos em alta"] = (
            None,
            None,
            arredondar(hardware["logicos"]),
        )

    for idx in range(1, LIMITE_PROCESSOS + 1):
        chave = f"top processo {idx:02d}"
        if idx <= len(top_procs):
            pr = top_procs[idx - 1]
            mapa[chave] = pr["uso"]
            mapa_meta[chave] = (pr["processo"][:80], pr["nucleo"], arredondar(pr["pid"]))
        else:
            mapa[chave] = Decimal("0.00")
            mapa_meta[chave] = ("-", "-", Decimal("0.00"))

    capturas = []
    atualizacoes_meta = []
    for comp in componentes.values():
        nome_norm = comp["nome"].strip().lower()
        if nome_norm in mapa:
            valor = mapa[nome_norm]
        elif len(componentes) == 1 and comp["tipo"] == "CPU":
            valor = dados["cpu_geral"]
        else:
            continue

        faixas = [f for f in comp["faixas"] if f["minimo"] <= valor <= f["maximo"]]
        if len(faixas) != 1:
            raise RuntimeError(f"Valor de {comp['nome']} ({valor}) não corresponde a exatamente um limite ativo.")

        capturas.append((valor, comp["id"], faixas[0]["id_parametro"], comp["nome"], faixas[0]["criticidade"]))
        if nome_norm in mapa_meta:
            modelo, fabricante, capacidade = mapa_meta[nome_norm]
            atualizacoes_meta.append((modelo, fabricante, capacidade, comp["id"]))

    if not capturas:
        raise RuntimeError(f"Nenhum componente CPU compatível encontrado para {NUMERO_SERIE}.")
    return capturas, atualizacoes_meta


def salvar_capturas(dados, hardware=None):
    conexao = mysql.connect(**DB_CONFIG)
    cursor = None
    try:
        cursor = conexao.cursor(dictionary=True)
        capturas, atualizacoes_meta = buscar_capturas_com_parametros_ativos(cursor, dados, hardware)
        momento = datetime.now()
        if atualizacoes_meta:
            cursor.executemany(
                """
                UPDATE componente
                SET modelo = COALESCE(%s, modelo),
                    fabricante = COALESCE(%s, fabricante),
                    capacidade = COALESCE(%s, capacidade)
                WHERE id = %s
                """,
                atualizacoes_meta,
            )
        cursor.executemany(
            "INSERT INTO captura (valor, id_componente, parametroId, criado_em) VALUES (%s, %s, %s, %s)",
            [(val, id_comp, id_par, momento) for val, id_comp, id_par, _, _ in capturas],
        )
        conexao.commit()
        return capturas, momento
    except Exception:
        conexao.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        conexao.close()


def gerar_relatorio(historico, hardware):
    if not historico:
        print("Nenhuma captura realizada para gerar relatório.")
        return None, None

    nome_arquivo = f"relatorio_cpu_{NUMERO_SERIE}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    arquivo = io.BytesIO()
    pdf = SimpleDocTemplate(arquivo)
    estilos = getSampleStyleSheet()
    conteudo = []

    def adicionar(texto, estilo="Normal"):
        conteudo.append(Paragraph(escape(str(texto)), estilos[estilo]))
        conteudo.append(Spacer(1, 10))

    estilo_tabela = TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.darkblue),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("PADDING", (0, 0), (-1, -1), 6),
    ])

    adicionar(f"RELATÓRIO DE MONITORAMENTO DE CPU - {NUMERO_SERIE}", "Title")

    adicionar("1. Período e hardware", "Heading2")
    max_txt = f"{hardware['max_ghz']} GHz" if hardware["max_ghz"] else "N/D"
    adicionar(f"Processador: {hardware['modelo']} ({hardware['fisicos']} físicos / {hardware['logicos']} lógicos | Máx: {max_txt})")
    adicionar(f"Início: {historico[0]['horario']} | Última captura: {historico[-1]['horario']} | Ciclos: {len(historico)}")

    adicionar("2. Estatísticas dos indicadores de CPU", "Heading2")
    cpus = [c["cpu_geral"] for c in historico]
    pico_cpu = max(historico, key=lambda c: c["cpu_geral"])
    pico_nucleos = max(historico, key=lambda c: c["nucleos_alta"])
    freqs = [c["freq_ghz"] for c in historico if c["freq_ghz"] is not None]
    altos = [c["nucleos_alta"] for c in historico]
    procs = [c["total_processos"] for c in historico]

    tabela_kpis = [
        ["Indicador", "Mínimo", "Máximo", "Média", "Status no Pico"],
        ["Uso Geral da CPU", f"{min(cpus):.2f}%", f"{max(cpus):.2f}%", f"{mean(cpus):.2f}%", pico_cpu["criticidade"]],
        ["Núcleos >= 80%", f"{min(altos)}/{hardware['logicos']}", f"{max(altos)}/{hardware['logicos']}", f"{mean(altos):.1f}/{hardware['logicos']}", f"{pico_nucleos['nucleos_alta_criticidade']} ({pico_nucleos['nucleos_alta_pct']:.1f}%)"],
        ["Frequência Atual", f"{min(freqs):.2f} GHz" if freqs else "N/D", f"{max(freqs):.2f} GHz" if freqs else "N/D", f"{mean(freqs):.2f} GHz" if freqs else "N/D", pico_cpu.get("condicao_criticidade", "-")],
        ["Processos Ativos", str(min(procs)), str(max(procs)), f"{mean(procs):.1f}", "-"],
    ]
    t1 = Table(tabela_kpis)
    t1.setStyle(estilo_tabela)
    conteudo.extend([t1, Spacer(1, 14)])
    adicionar(f"Pico de CPU ({pico_cpu['cpu_geral']:.2f}% - {pico_cpu['criticidade']}) registrado em {pico_cpu['horario']}.")

    adicionar("3. Distribuição de status e condição de desempenho", "Heading2")
    cont_crit = Counter(c.get("cpu_discretizacao", c["criticidade"]).upper() for c in historico)
    status_unicos = list(dict.fromkeys(["NORMAL", "ALERTA / MONITORAR", "CRITICA / INVESTIGAR", "CRITICA", "OFFLINE", *cont_crit.keys()]))
    adicionar("Criticidade CPU: " + " | ".join(f"{st}: {cont_crit[st]}" for st in status_unicos))
    cont_nucleos = Counter(c["nucleos_alta_criticidade"].upper() for c in historico)
    adicionar("Criticidade Núcleos >= 80%: " + " | ".join(f"{st}: {cont_nucleos[st]}" for st in ["BAIXO", "ALERTA", "CRITICO"]))
    for (cond, sub, crit), qtd in Counter((c["condicao"], c.get("condicao_subtitulo", ""), c.get("condicao_criticidade", "NORMAL")) for c in historico).most_common():
        adicionar(f"Condição [{crit}]: {cond} ({sub}) — {qtd} ciclo(s)")

    adicionar("4. Top 5 processos no ciclo de pico", "Heading2")
    tabela_procs = [["Pos.", "PID", "Processo", "Uso CPU", "Núcleo"]]
    for idx, pr in enumerate(pico_cpu["processos"], start=1):
        tabela_procs.append([f"{idx:02d}", str(pr["pid"]), pr["processo"][:30], f"{pr['uso']:.2f}%", pr["nucleo"]])
    t2 = Table(tabela_procs)
    t2.setStyle(estilo_tabela)
    conteudo.extend([t2, Spacer(1, 14)])

    adicionar("5. Conclusão", "Heading2")
    teve_offline = any(c.get("cpu_discretizacao") == "OFFLINE" for c in historico)
    status_pico = pico_cpu.get("cpu_discretizacao", pico_cpu["criticidade"]).upper()
    if teve_offline:
        adicionar("Alerta de disponibilidade: foram registradas mais de 5 capturas consecutivas em 0% (servidor OFFLINE).")
    elif status_pico in CRITICIDADES_RISCO:
        adicionar(f"Componente em risco: CPU atingiu criticidade {status_pico} ({pico_cpu['cpu_geral']:.2f}%).")
    else:
        adicionar("A CPU operou dentro das faixas esperadas durante todo o período monitorado.")
    adicionar("As criticidades seguem a discretização dinâmica de CPU/núcleos e os parâmetros ativos do banco optikus.")

    pdf.build(conteudo)
    arquivo.seek(0)
    print("Relatório gerado temporariamente na memória.")
    return arquivo, nome_arquivo


def enviar_relatorio_slack(arquivo, nome_arquivo):
    if not SLACK_BOT_TOKEN or not SLACK_CHANNEL_ID:
        raise RuntimeError("Configure SLACK_BOT_TOKEN e SLACK_CHANNEL_ID.")

    from slack_sdk import WebClient
    cliente = WebClient(token=SLACK_BOT_TOKEN, timeout=30)
    arquivo.seek(0)
    cliente.files_upload_v2(
        channel=SLACK_CHANNEL_ID,
        file=arquivo,
        filename=nome_arquivo,
        title=nome_arquivo,
        initial_comment=f"Relatório de monitoramento de CPU - {NUMERO_SERIE}",
    )
    print("Relatório enviado ao Slack.")


def processar_relatorios(fila, hardware):
    while True:
        historico = fila.get()
        arquivo = None
        try:
            if historico is None:
                return
            arquivo, nome_arquivo = gerar_relatorio(historico, hardware)
            if arquivo:
                enviar_relatorio_slack(arquivo, nome_arquivo)
        except Exception as erro:
            print(f"Erro no relatório ou envio ao Slack: {erro}")
        finally:
            if arquivo is not None:
                arquivo.close()
            fila.task_done()


def agendar_relatorios(parar, trava, janela, fila):
    proximo = time.monotonic() + INTERVALO_RELATORIO
    while not parar.wait(max(0, proximo - time.monotonic())):
        with trava:
            lote = janela[:]
            janela.clear()
        if lote:
            fila.put(lote)
        else:
            print("Período sem capturas salvas; relatório não gerado.")
        proximo += INTERVALO_RELATORIO


def main():
    hardware = obter_info_hardware()
    print(f"Coletor de CPU iniciado para {NUMERO_SERIE} ({hardware['modelo']}). Ctrl+C para encerrar.")

    historico_capturas, janela = [], []
    estado_streaks = {"zero": 0, "critico": 0}
    trava, parar, fila = threading.Lock(), threading.Event(), Queue()
    trabalhador = threading.Thread(target=processar_relatorios, args=(fila, hardware))
    agendador = threading.Thread(target=agendar_relatorios, args=(parar, trava, janela, fila))
    trabalhador.start()
    agendador.start()

    while True:
        try:
            inicio = time.monotonic()
            dados = coletar_metricas(hardware, estado_streaks)
            capturas, momento = salvar_capturas(dados, hardware)
            criticidade_bd = next(
                (c[4] for c in capturas if c[3].strip().lower() == "processador"),
                capturas[0][4],
            )
            cpu_status = dados["cpu_discretizacao"]
            pico_n, pico_v = dados["pico_nucleo"]

            print(f"\n[{momento.strftime('%Y-%m-%d %H:%M:%S')}] Captura salva ({len(capturas)} métricas no banco):")
            print(f"  CPU: {dados['cpu_geral']}% [{cpu_status} | BD: {criticidade_bd}] | Núcleos >=80%: {dados['nucleos_alta']}/{hardware['logicos']} ({dados['nucleos_alta_pct']}% - {dados['nucleos_alta_criticidade']}) | Pico: {pico_n} ({pico_v}%)")
            print(f"  Frequência: {dados['freq_ghz']} GHz ({dados['freq_pct']}%) | Condição [{dados['condicao_criticidade']}]: {dados['condicao']} ({dados['condicao_subtitulo']})")
            print(f"  Processos: {len(dados['processos'])} / {dados['total_processos']}")
            for idx, pr in enumerate(dados["processos"], start=1):
                print(f"    {idx:02d} | {pr['processo']} | {pr['uso']}% | {pr['nucleo']}")

            registro = {
                "horario": momento.strftime("%d/%m/%Y %H:%M:%S"),
                "cpu_geral": float(dados["cpu_geral"]),
                "criticidade": cpu_status,
                "criticidade_bd": criticidade_bd,
                "cpu_discretizacao": cpu_status,
                "capturas_zero_consecutivas": dados["capturas_zero_consecutivas"],
                "capturas_criticas_consecutivas": dados["capturas_criticas_consecutivas"],
                "nucleos_alta": dados["nucleos_alta"],
                "nucleos_alta_pct": float(dados["nucleos_alta_pct"]),
                "nucleos_alta_criticidade": dados["nucleos_alta_criticidade"],
                "freq_ghz": float(dados["freq_ghz"]) if dados["freq_ghz"] is not None else None,
                "total_processos": dados["total_processos"],
                "condicao": dados["condicao"],
                "condicao_subtitulo": dados["condicao_subtitulo"],
                "condicao_criticidade": dados["condicao_criticidade"],
                "processos": [{**pr, "uso": float(pr["uso"])} for pr in dados["processos"]],
            }
            historico_capturas.append(registro)
            with trava:
                janela.append(registro)

            espera = INTERVALO_SEGUNDOS - (time.monotonic() - inicio)
            if espera > 0:
                time.sleep(espera)

        except KeyboardInterrupt:
            print("\nMonitoramento encerrado pelo usuário.")
            parar.set()
            agendador.join()
            if historico_capturas:
                fila.put(historico_capturas[:])
            fila.put(None)
            trabalhador.join()
            break

        except (MySQLError, p.Error, OSError, RuntimeError, ValueError) as erro:
            print("Erro ao coletar ou salvar métricas: " + str(erro))
            time.sleep(5)


if __name__ == "__main__":
    main()'''

from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")
from datetime import datetime, timedelta
from statistics import mean
from collections import Counter, defaultdict
import math


def instalar_relatorios(contexto, geral):
    # Adaptador externo: nenhuma função original é reescrita.
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib import colors
    from xml.sax.saxutils import escape
    import re
    import io
    original = contexto['gerar_relatorio']
    serie = contexto['NUMERO_SERIE']
    seguro = re.sub(r'[^\w.-]', '_', serie)

    def enviar_por_tipo(tipo, arquivo, nome):
        from slack_sdk import WebClient
        token = os.environ.get('SLACK_BOT_TOKEN', '').strip()
        canal = os.environ.get('SLACK_CHANNEL_' + tipo.upper(), '').strip()
        if not token or not canal:
            raise RuntimeError('Configure SLACK_BOT_TOKEN e SLACK_CHANNEL_' + tipo.upper())
        arquivo.seek(0)
        WebClient(token=token, timeout=30).files_upload_v2(
            channel=canal, file=arquivo, filename=nome, title=nome,
            initial_comment=f'Relatório {tipo} - {serie}')
        print(f'Relatório {tipo} enviado ao Slack.')

    def pdf(tipo, titulo, blocos):
        estilos = getSampleStyleSheet()
        elementos = [Paragraph(escape(titulo), estilos['Title']), Paragraph(escape(f'Servidor: {serie}'), estilos['Normal'])]
        for bloco in blocos:
            if isinstance(bloco, str):
                elementos.extend([Paragraph(escape(bloco), estilos['Normal']), Spacer(1, 9)])
            else:
                tabela = Table(bloco, repeatRows=1)
                tabela.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.darkblue),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),0.4,colors.grey),('FONTSIZE',(0,0),(-1,-1),9)]))
                elementos.extend([tabela, Spacer(1,12)])
        with io.BytesIO() as arquivo:
            SimpleDocTemplate(arquivo).build(elementos)
            try:
                enviar_por_tipo(tipo, arquivo, f'relatorio_{tipo}_{seguro}_{datetime.now():%Y%m%d_%H%M%S_%f}.pdf')
            except Exception as erro:
                print(f'Erro no envio ao Slack ({tipo}): {erro}')

    def ram(historico):
        valores = [c['Memoria']['valor'] for c in historico]
        pico = max(historico, key=lambda c:c['Memoria']['valor'])
        status = pico['Memoria']['criticidade']
        cont = Counter(c['Memoria']['criticidade'].upper().replace('Í','I') for c in historico)
        risco = any(k != 'NORMAL' and v for k,v in cont.items())
        pdf('ram','RELATÓRIO DE MEMÓRIA RAM',[
            f"Início: {historico[0]['horario']} | Fim: {historico[-1]['horario']} | Ciclos: {len(historico)}",
            [['Mínimo','Máximo','Média'],[f'{min(valores):.2f}%',f'{max(valores):.2f}%',f'{mean(valores):.2f}%']],
            f"Pico: {pico['horario']} | Criticidade: {status}",
            [['Criticidade','Capturas']]+[[k,str(cont[k])] for k in dict.fromkeys(['NORMAL','ALERTA','CRITICO',*cont])],
            'Risco no pico: '+('Sim' if status.upper()!='NORMAL' else 'Não'),
            'Conclusão: '+('O período apresentou criticidades fora de NORMAL e requer atenção.' if risco else 'Todas as capturas permaneceram em NORMAL.')])

    def previsao(historico):
        agora = datetime.strptime(historico[-1]['horario'],'%d/%m/%Y %H:%M:%S')
        atual = historico[-1]['CPU']['valor']
        conexao = contexto['mysql'].connect(**contexto['DB_CONFIG'])
        cursor = None
        try:
            cursor = conexao.cursor(dictionary=True)
            cursor.execute('''SELECT c.id FROM componente c JOIN tipo_componente t ON t.id=c.id_tipo JOIN servidor s ON s.id=c.id_servidor JOIN equipamento e ON e.id=s.id_equipamento WHERE e.numero_serie=%s AND c.status='ATIVO' AND t.nome='CPU' ''',(serie,))
            ids = cursor.fetchall()
            if len(ids)!=1: raise RuntimeError('CPU geral não identificada unicamente.')
            cid=ids[0]['id']
            cursor.execute('SELECT valor_minimo, valor_maximo, criticidade FROM parametro_limite WHERE id_componente=%s AND ativo=1 ORDER BY valor_minimo',(cid,))
            limites=cursor.fetchall()
            cursor.execute('''SELECT a.criado_em, a.valor, p.criticidade FROM captura a JOIN parametro_limite p ON p.id=a.parametroId WHERE a.id_componente=%s AND a.criado_em >= %s AND a.criado_em <= %s ORDER BY a.criado_em''',(cid,agora-timedelta(days=30),agora))
            linhas=cursor.fetchall()
        finally:
            if cursor is not None: cursor.close()
            conexao.close()
        minutos=defaultdict(list)
        for l in linhas: minutos[l['criado_em'].replace(second=0,microsecond=0)].append(l)
        pontos=[(t,mean(float(l['valor']) for l in ls)) for t,ls in sorted(minutos.items())]
        recentes=[(t,v) for t,v in pontos if t>=agora-timedelta(minutes=30)]
        blocos=[f'Última captura geral: {agora:%d/%m/%Y %H:%M:%S} | CPU: {atual:.2f}% | {historico[-1]["CPU"]["criticidade"]}', 'Coleta geral: 60 segundos. Histórico do banco agregado por minuto; pode incluir capturas do coletor detalhado quando o componente é compartilhado.', 'Limites ativos no banco:', [['Mínimo (%)','Máximo (%)','Criticidade']]+[[str(l['valor_minimo']),str(l['valor_maximo']),str(l['criticidade'])] for l in limites]]
        crit=[float(l['valor_minimo']) for l in limites if str(l['criticidade']).upper().replace('Í','I') in ('CRITICO','CRITICA')]
        alvo=min(crit) if crit else None
        blocos.append('Referências solicitadas: atenção 80%, crítico 90%. '+('Limite crítico efetivo do banco: '+str(alvo)+'%.' if alvo is not None else 'Limite crítico não identificado no banco.'))
        if len(recentes)>=3:
            x=[(t-agora).total_seconds()/60 for t,v in recentes]; y=[v for t,v in recentes]
            xm,ym=mean(x),mean(y); den=sum((a-xm)**2 for a in x)
            b=sum((a-xm)*(v-ym) for a,v in zip(x,y))/den; a=ym-b*xm
            sst=sum((v-ym)**2 for v in y); r2=1-sum((v-a-b*t)**2 for t,v in zip(x,y))/sst if sst else None
            qualidade='Indefinida (série constante)' if r2 is None else ('Alta' if r2>=.7 else 'Média' if r2>=.4 else 'Baixa')
            blocos.append(f'Tendência: {b:+.3f} pontos percentuais/min | R²: '+(f'{r2:.3f}' if r2 is not None else 'N/D')+f' | Confiabilidade do ajuste: {qualidade}. Amostras: {len(y)} de aproximadamente 30 minutos.')
            for limite in dict.fromkeys([90.0]+([alvo] if alvo is not None else [])):
                tempo=(limite-a)/b if b>0 else math.inf
                texto='Já atingido na captura atual' if atual>=limite else ('Projeção já acima do limite' if a>=limite else (f'{tempo:.1f} min' if 0<=tempo<=60 else 'Sem cruzamento previsto nos próximos 60 min'))
                blocos.append(f'Tempo até {limite:g}%: {texto}.')
            blocos.append([['Horizonte (min)','Projeção CPU (%)']]+[[str(i),f'{max(0,min(100,a+b*i)):.2f}'] for i in range(0,61,10)])
        else: blocos.append('Histórico insuficiente para regressão: mínimo de 3 minutos distintos. Não há previsão disponível.')
        grupos=defaultdict(list)
        for t,v in pontos:
            if t.date()<agora.date(): grupos[t.hour].append(v)
        h=grupos[agora.hour]
        blocos.append(f'Mesmo horário nos dias anteriores (até 30 dias): '+(f'média {mean(h):.2f}%, faixa {min(h):.2f}% a {max(h):.2f}%, n={len(h)}. '+('Dentro da faixa observada.' if min(h)<=atual<=max(h) else 'Fora da faixa observada.') if h else 'Sem histórico disponível.'))
        blocos.append([['Hora','Média (%)','Mín. (%)','Máx. (%)','Amostras']]+[[f'{i:02d}h',*( [f'{mean(grupos[i]):.2f}',f'{min(grupos[i]):.2f}',f'{max(grupos[i]):.2f}',str(len(grupos[i]))] if grupos[i] else ['N/D']*4)] for i in range(24)])
        blocos.append('Capturas originais dos últimos 30 minutos (timestamp e criticidade registrada):')
        blocos.append([['Timestamp','CPU (%)','Criticidade']]+[[l['criado_em'].strftime('%d/%m/%Y %H:%M:%S'),str(l['valor']),str(l['criticidade'])] for l in linhas if l['criado_em']>=agora-timedelta(minutes=30)])
        blocos.append('R² mede ajuste histórico, não garantia de previsão. Projeção linear limitada a 60 minutos; valores exibidos entre 0 e 100%.')
        pdf('previsao_cpu','RELATÓRIO PREDITIVO DE CPU',blocos)

    def gerar(historico,*args):
        arquivo,nome=original(historico,*args)
        if geral and historico:
            for funcao in (ram,previsao):
                try: funcao(historico)
                except Exception as erro: print(f'Erro no relatório adicional {funcao.__name__}: {erro}')
        return arquivo,nome
    contexto['gerar_relatorio']=gerar
    contexto['enviar_relatorio_slack'] = lambda arquivo, nome: enviar_por_tipo('geral' if geral else 'cpu', arquivo, nome)

def executar_coletor(codigo, nome):
    contexto = {"__name__": "optikus_coletor", "__file__": __file__}
    exec(compile(codigo, nome, "exec"), contexto)
    contexto["INTERVALO_SEGUNDOS"] = 60
    contexto["INTERVALO_RELATORIO"] = 120
    instalar_relatorios(contexto, nome == "Script_Capturas.py")
    contexto["main"]()


def iniciar_coletores():
    processos = []
    try:
        for modo in ("--geral", "--cpu"):
            processos.append(subprocess.Popen([sys.executable, os.path.abspath(__file__), modo]))
        for processo in processos:
            processo.wait()
    except KeyboardInterrupt:
        # Ctrl+C no terminal é recebido também pelos processos filhos.
        # Aguarda a finalização e o envio dos relatórios originais.
        print("\nAguardando encerramento dos coletores...")
        for processo in processos:
            processo.wait()
    except OSError:
        for processo in processos:
            if processo.poll() is None:
                processo.terminate()
        for processo in processos:
            processo.wait()
        raise
    return next((p.returncode for p in processos if p.returncode), 0)


if __name__ == "__main__":
    if sys.argv[1:] == ["--geral"]:
        executar_coletor(COLETOR_GERAL, "Script_Capturas.py")
    elif sys.argv[1:] == ["--cpu"]:
        executar_coletor(COLETOR_CPU, "Coletor_CPU.py")
    elif not sys.argv[1:]:
        sys.exit(iniciar_coletores())
    else:
        sys.exit("Uso: python Optikus_Coletor_Unificado.py [--geral | --cpu]")
