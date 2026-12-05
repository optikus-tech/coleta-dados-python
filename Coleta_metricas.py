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


DB_CONFIG = {
    "host": os.environ["DB_HOST"],
    "port": int(os.environ.get("DB_PORT", "3306")),
    "user": os.environ["DB_USER"],
    "password": os.environ["DB_PASSWORD"],
    "database": os.environ["DB_NAME"],
}

NUMERO_SERIE = os.environ["NUMERO_SERIE"]

INTERVALO_RELATORIO = 120
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID", "C0CMBTJ4P1R")

INTERVALO_SEGUNDOS = 10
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


DB_CONFIG = {
    "host": os.environ["DB_HOST"],
    "port": int(os.environ.get("DB_PORT", "3306")),
    "user": os.environ["DB_USER"],
    "password": os.environ["DB_PASSWORD"],
    "database": os.environ["DB_NAME"],
}

NUMERO_SERIE = os.environ["NUMERO_SERIE"]

INTERVALO_SEGUNDOS = 10
JANELA_AMOSTRAGEM = 1.0
INTERVALO_RELATORIO = 20
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID", "C0CMBTJ4P1R")

CPU_CONFIG = {
    "LIMIAR_NUCLEO_ALTO_PCT": Decimal("80.00"),
    "LIMIAR_PICO_CPU_PCT": Decimal("80.00"),
    "CPU": {
        "REGRA_A_USO_MIN": Decimal("85.00"),
        "REGRA_A_FREQ_REL_MIN": Decimal("80.00"),
        "REGRA_A_NUCLEOS_80_MIN": Decimal("50.00"),
        "REGRA_A_CONSECUTIVAS": 2,
        "FREQ_BAIXA_USO_MIN": Decimal("80.00"),
        "FREQ_BAIXA_REL_MAX": Decimal("60.00"),
        "FREQ_BAIXA_CONSECUTIVAS": 2,
        "NUCLEO_ISOLADO_QTD": 1,
        "NUCLEO_ISOLADO_CONSECUTIVAS_X": 3,
        "CARGA_ELEVADA_USO_MIN": Decimal("70.00"),
        "CARGA_ELEVADA_USO_MAX": Decimal("85.00"),
        "CARGA_ELEVADA_NUCLEOS_80_MIN": Decimal("25.00"),
        "CARGA_ELEVADA_NUCLEOS_80_MAX": Decimal("50.00"),
        "CARGA_ELEVADA_CONSECUTIVAS": 2,
        "NORMAL_USO_MAX": Decimal("70.00"),
        "NORMAL_NUCLEOS_80_MAX": Decimal("25.00"),
        "BOOST_SAUDAVEL_FREQ_REL_MIN": Decimal("80.00"),
    },
    "PROCESSOS": {
        "ATENCAO_USO_MIN_X1": Decimal("15.00"),
        "ATENCAO_CONSECUTIVAS_Y1": 3,
        "CRITICO_USO_MIN_X2": Decimal("40.00"),
        "CRITICO_CONSECUTIVAS_Y2": 5,
        "LIMITE_RANKING": 5,
    },
}

LIMITE_PROCESSOS = CPU_CONFIG["PROCESSOS"]["LIMITE_RANKING"]
LIMITE_CAPTURAS_CONSECUTIVAS = 5
LIMIAR_NUCLEO_ALTO = CPU_CONFIG["LIMIAR_NUCLEO_ALTO_PCT"]
CENTESIMO = Decimal("0.01")
NUM_CPUS_LOGICOS = p.cpu_count(logical=True) or 1
NUM_CPUS_FISICOS = p.cpu_count(logical=False) or NUM_CPUS_LOGICOS
CRITICIDADES_RISCO = {
    "ALTO",
    "CRITICO",
    "CRÍTICO",
    "CRITICA",
    "CRÍTICA",
    "CRITICO / INVESTIGAR",
    "CRÍTICO / INVESTIGAR",
    "CRITICA / INVESTIGAR",
    "CRÍTICA / INVESTIGAR",
    "ALERTA",
    "ALERTA / MONITORAR",
    "OFFLINE",
}


def arredondar(valor):
    return Decimal(str(valor)).quantize(CENTESIMO, rounding=ROUND_HALF_UP)


def limitar_intervalo(valor, minimo, maximo):
    return arredondar(max(float(minimo), min(float(maximo), float(valor))))


def limitar_pct(valor):
    return limitar_intervalo(valor, 0.0, 100.0)


def formatar_pt(valor, casas=1):
    if valor is None:
        return "indisponível"
    return f"{float(valor):.{casas}f}".replace(".", ",")


def gerar_rotulos_nucleos(total_nucleos):
    try:
        total = max(0, int(total_nucleos or 0))
    except (TypeError, ValueError):
        total = 0
    digitos = 3 if total >= 100 else 2
    return [f"C{i:0{digitos}d}" for i in range(total)]


def obter_load_1m():
    for leitor in (getattr(p, "getloadavg", None), getattr(os, "getloadavg", None)):
        if callable(leitor):
            try:
                carga = leitor()
                if carga and len(carga) >= 1 and carga[0] is not None:
                    val = Decimal(str(carga[0]))
                    if val.is_finite() and val >= Decimal("0.00"):
                        return arredondar(val)
            except (AttributeError, OSError, p.Error, ValueError, TypeError, ArithmeticError):
                continue
    return None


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

    if not modelo and platform.system() == "Linux":
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8") as arquivo:
                for linha in arquivo:
                    if linha.startswith("model name"):
                        modelo = linha.split(":", 1)[1].strip()
                        break
        except OSError:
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


def obter_nucleo(proc, total_nucleos=None):
    try:
        total = max(1, int(total_nucleos or NUM_CPUS_LOGICOS or 1))
    except (TypeError, ValueError):
        total = max(1, NUM_CPUS_LOGICOS)
    digitos = 3 if total >= 100 else 2
    if hasattr(proc, "cpu_num"):
        try:
            n = proc.cpu_num()
            if n is not None and n >= 0:
                return f"C{n:0{digitos}d}"
        except (p.NoSuchProcess, p.AccessDenied, AttributeError):
            pass
    return f"C{proc.pid % total:0{digitos}d}"


def criar_estado_streaks():
    return {
        "zero": 0,
        "critico": 0,
        "regra_a": 0,
        "freq_baixa_sob_carga": 0,
        "nucleo_isolado": 0,
        "carga_elevada": 0,
        "processos": {},
    }


def garantir_estado_streaks(estado_streaks=None):
    if not isinstance(estado_streaks, dict):
        return criar_estado_streaks()
    for chave in ("zero", "critico", "regra_a", "freq_baixa_sob_carga", "nucleo_isolado", "carga_elevada"):
        valor = estado_streaks.get(chave)
        estado_streaks[chave] = int(valor) if isinstance(valor, (int, float)) and valor >= 0 else 0
    if not isinstance(estado_streaks.get("processos"), dict):
        estado_streaks["processos"] = {}
    return estado_streaks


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


def classificar_nucleos_alta(nucleos_alta, total_nucleos, nucleo_isolado_ativo=False):
    if not total_nucleos or total_nucleos <= 0:
        return "BAIXO", Decimal("0.00")

    pct = limitar_pct((Decimal(nucleos_alta) / Decimal(total_nucleos)) * Decimal("100"))
    if pct >= CPU_CONFIG["CPU"]["REGRA_A_NUCLEOS_80_MIN"]:
        return "CRITICO", pct
    if pct >= CPU_CONFIG["CPU"]["CARGA_ELEVADA_NUCLEOS_80_MIN"] or nucleo_isolado_ativo:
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


def avaliar_estado_cpu(
    uso_cpu,
    freq_relativa_pct,
    qtd_nucleos_acima_80,
    total_nucleos,
    estado_streaks=None,
    load_1m=None,
    nucleo_isolado_rotulo=None,
):
    regras = CPU_CONFIG["CPU"]
    limiar_nucleo_txt = int(CPU_CONFIG["LIMIAR_NUCLEO_ALTO_PCT"])
    estado_streaks = garantir_estado_streaks(estado_streaks)

    U = limitar_pct(uso_cpu if uso_cpu is not None else 0)
    F = None
    if freq_relativa_pct is not None:
        try:
            F = limitar_intervalo(freq_relativa_pct, 0.0, 120.0)
        except (TypeError, ValueError):
            F = None

    try:
        total_n = max(0, int(total_nucleos or 0))
    except (TypeError, ValueError):
        total_n = 0
    try:
        qtd_80 = max(0, int(qtd_nucleos_acima_80 or 0))
    except (TypeError, ValueError):
        qtd_80 = 0

    N80 = limitar_pct((Decimal(qtd_80) / Decimal(total_n)) * Decimal("100")) if total_n > 0 else Decimal("0.00")

    load_val = None
    if load_1m is not None:
        try:
            tmp_load = Decimal(str(load_1m))
            if tmp_load.is_finite() and tmp_load >= Decimal("0.00"):
                load_val = arredondar(tmp_load)
        except (ValueError, TypeError, ArithmeticError):
            load_val = None

    estado_streaks["zero"] = estado_streaks["zero"] + 1 if U <= Decimal("0.00") else 0
    estado_streaks["critico"] = estado_streaks["critico"] + 1 if U > Decimal("80.00") else 0

    eh_regra_a = (
        U >= regras["REGRA_A_USO_MIN"]
        and F is not None
        and F >= regras["REGRA_A_FREQ_REL_MIN"]
        and N80 >= regras["REGRA_A_NUCLEOS_80_MIN"]
    )
    eh_freq_baixa = (
        U >= regras["FREQ_BAIXA_USO_MIN"]
        and F is not None
        and F < regras["FREQ_BAIXA_REL_MAX"]
    )
    eh_nucleo_isolado = qtd_80 == regras["NUCLEO_ISOLADO_QTD"]
    eh_carga_elevada = (
        (regras["CARGA_ELEVADA_USO_MIN"] <= U < regras["CARGA_ELEVADA_USO_MAX"])
        or (regras["CARGA_ELEVADA_NUCLEOS_80_MIN"] <= N80 < regras["CARGA_ELEVADA_NUCLEOS_80_MAX"])
    )

    estado_streaks["regra_a"] = estado_streaks["regra_a"] + 1 if eh_regra_a else 0
    estado_streaks["freq_baixa_sob_carga"] = estado_streaks["freq_baixa_sob_carga"] + 1 if eh_freq_baixa else 0
    estado_streaks["nucleo_isolado"] = estado_streaks["nucleo_isolado"] + 1 if eh_nucleo_isolado else 0
    estado_streaks["carga_elevada"] = estado_streaks["carga_elevada"] + 1 if eh_carga_elevada else 0

    sequencias = {
        "regra_a": estado_streaks["regra_a"],
        "freq_baixa_sob_carga": estado_streaks["freq_baixa_sob_carga"],
        "nucleo_isolado": estado_streaks["nucleo_isolado"],
        "carga_elevada": estado_streaks["carga_elevada"],
    }

    if U <= Decimal("0.00") and estado_streaks["zero"] > LIMITE_CAPTURAS_CONSECUTIVAS:
        msg_off = "Servidor Offline - Sem resposta de CPU"
        sub_off = f"Mais de {LIMITE_CAPTURAS_CONSECUTIVAS} capturas consecutivas em 0%"
        return {
            "nivel": "offline",
            "status": "OFFLINE",
            "cpu_discretizacao": "OFFLINE",
            "criticidade": "OFFLINE",
            "tag_principal": msg_off,
            "resumo_curto": sub_off,
            "descricao": sub_off,
            "tags": [{"nivel": "critico", "texto": msg_off, "regra": "OFFLINE", "leituras": estado_streaks["zero"]}],
            "alertas": [{"nivel": "critico", "titulo": msg_off, "resumo": sub_off, "detalhe": sub_off, "status": "OFFLINE"}],
            "sequencias": sequencias,
            "nucleo_isolado_ativo": False,
            "tem_gargalo_fila": False,
        }

    uso_txt = formatar_pt(U, 1)
    freq_txt = formatar_pt(F, 1) if F is not None else "indisponível"
    n80_txt = formatar_pt(N80, 1)
    load_txt = formatar_pt(load_val, 1) if load_val is not None else None

    tem_gargalo_fila = load_val is not None and total_n > 0 and load_val > Decimal(total_n)

    tags = []
    alertas = []

    if sequencias["regra_a"] >= regras["REGRA_A_CONSECUTIVAS"]:
        texto_tag = "Possível gargalo de CPU" if tem_gargalo_fila else "Alta demanda e saturação de núcleos"
        resumo = (
            "Fila acima dos núcleos sob alta carga. Investigar gargalo."
            if tem_gargalo_fila
            else "CPU alta, clock elevado e maioria dos núcleos saturados."
        )
        detalhe = (
            f"Uso geral em {uso_txt}%, frequência em {freq_txt}% do máximo, {n80_txt}% dos núcleos acima de {limiar_nucleo_txt}% "
            f"e fila de execução ({load_txt}) acima dos {total_n} núcleos por {sequencias['regra_a']} leituras consecutivas."
            if tem_gargalo_fila
            else f"Uso geral em {uso_txt}%, frequência em {freq_txt}% do máximo e {n80_txt}% dos núcleos acima de {limiar_nucleo_txt}% por {sequencias['regra_a']} leituras consecutivas."
        )
        tags.append({"nivel": "critico", "texto": texto_tag, "regra": "REGRA_A", "leituras": sequencias["regra_a"]})
        alertas.append({"nivel": "critico", "titulo": texto_tag, "resumo": resumo, "detalhe": detalhe, "status": "Crítico / Investigar"})

    if sequencias["freq_baixa_sob_carga"] >= regras["FREQ_BAIXA_CONSECUTIVAS"]:
        texto_tag = "CPU alta com frequência reduzida"
        resumo = "Uso alto com clock reduzido. Checar temperatura ou energia."
        detalhe = f"Uso geral em {uso_txt}% com frequência reduzida ({freq_txt}% do máximo) por {sequencias['freq_baixa_sob_carga']} leituras consecutivas — possível aquecimento excessivo ou restrição de energia."
        tags.append({"nivel": "critico", "texto": texto_tag, "regra": "FREQ_BAIXA_SOB_CARGA", "leituras": sequencias["freq_baixa_sob_carga"]})
        alertas.append({"nivel": "critico", "titulo": texto_tag, "resumo": resumo, "detalhe": detalhe, "status": "Crítico / Investigar"})

    nucleo_isolado_ativo = sequencias["nucleo_isolado"] >= regras["NUCLEO_ISOLADO_CONSECUTIVAS_X"]
    if nucleo_isolado_ativo:
        texto_tag = "Núcleo isolado em alta persistente"
        nucleo_ref = f" ({nucleo_isolado_rotulo})" if nucleo_isolado_rotulo else ""
        resumo = (
            f"Núcleo {nucleo_isolado_rotulo} travado em alta. Checar processo único."
            if nucleo_isolado_rotulo
            else "1 núcleo travado em alta. Checar processo único."
        )
        detalhe = f"Apenas 1 núcleo{nucleo_ref} ficou acima de {limiar_nucleo_txt}% por {sequencias['nucleo_isolado']} leituras consecutivas — verificar travamento de processo único ou atividade incomum."
        tags.append({
            "nivel": "alerta",
            "texto": texto_tag,
            "regra": "NUCLEO_ISOLADO",
            "leituras": sequencias["nucleo_isolado"],
            "nucleo": nucleo_isolado_rotulo,
        })
        alertas.append({"nivel": "alerta", "titulo": texto_tag, "resumo": resumo, "detalhe": detalhe, "status": "Alerta"})

    if sequencias["carga_elevada"] >= regras["CARGA_ELEVADA_CONSECUTIVAS"]:
        texto_tag = "Carga elevada"
        resumo = "Consumo elevado mantido por várias leituras. Monitorar."
        detalhe = f"Uso geral em {uso_txt}% ou {n80_txt}% dos núcleos acima de {limiar_nucleo_txt}% por {sequencias['carga_elevada']} leituras consecutivas."
        tags.append({"nivel": "alerta", "texto": texto_tag, "regra": "CARGA_ELEVADA", "leituras": sequencias["carga_elevada"]})
        alertas.append({"nivel": "alerta", "titulo": texto_tag, "resumo": resumo, "detalhe": detalhe, "status": "Alerta"})

    critico_ativo = next((t for t in tags if t["nivel"] == "critico"), None)
    alerta_ativo = next((t for t in tags if t["nivel"] == "alerta"), None)

    if critico_ativo:
        alerta_crit = next(a for a in alertas if a["nivel"] == "critico")
        nivel = "critico"
        status = "Crítico / Investigar"
        cpu_discretizacao = "CRÍTICO / INVESTIGAR"
        criticidade = "CRITICO"
        tag_principal = critico_ativo["texto"]
        resumo_curto = alerta_crit["resumo"]
        descricao = alerta_crit["detalhe"]
    elif alerta_ativo:
        alerta_at = next(a for a in alertas if a["nivel"] == "alerta")
        nivel = "alerta"
        status = "Alerta"
        cpu_discretizacao = "ALERTA"
        criticidade = "ALERTA"
        tag_principal = alerta_ativo["texto"]
        resumo_curto = alerta_at["resumo"]
        descricao = alerta_at["detalhe"]
    elif U < regras["NORMAL_USO_MAX"] and N80 < regras["NORMAL_NUCLEOS_80_MAX"]:
        nivel = "normal"
        status = "Normal"
        cpu_discretizacao = "NORMAL"
        criticidade = "NORMAL"
        if F is not None and F >= regras["BOOST_SAUDAVEL_FREQ_REL_MIN"]:
            tag_principal = "Boost pontual saudável"
            resumo_curto = "Carga baixa com aumento pontual de frequência. Saudável."
            descricao = f"Uso geral em {uso_txt}% com frequência em {freq_txt}% do máximo e apenas {n80_txt}% dos núcleos acima de {limiar_nucleo_txt}%."
        else:
            tag_principal = "Operação normal"
            resumo_curto = "Processador e núcleos operando dentro da faixa normal."
            descricao = f"Uso geral em {uso_txt}% e {n80_txt}% dos núcleos acima de {limiar_nucleo_txt}%."
        tags.append({"nivel": "normal", "texto": tag_principal, "regra": "NORMAL", "leituras": 1})
    else:
        nivel = "alerta"
        status = "Alerta"
        cpu_discretizacao = "ALERTA"
        criticidade = "ALERTA"
        tag_principal = "Elevação pontual em observação"
        resumo_curto = "Pico pontual detectado. Aguardando confirmação."
        descricao = f"Leitura pontual com uso em {uso_txt}% e {n80_txt}% dos núcleos acima de {limiar_nucleo_txt}%. Aguardando {regras['CARGA_ELEVADA_CONSECUTIVAS']} leituras consecutivas para confirmar alerta."
        tags.append({"nivel": "alerta", "texto": tag_principal, "regra": "TRANSITORIO", "leituras": 1})

    return {
        "nivel": nivel,
        "status": status,
        "cpu_discretizacao": cpu_discretizacao,
        "criticidade": criticidade,
        "tag_principal": tag_principal,
        "resumo_curto": resumo_curto,
        "descricao": descricao,
        "tags": tags,
        "alertas": alertas,
        "sequencias": sequencias,
        "nucleo_isolado_ativo": nucleo_isolado_ativo,
        "tem_gargalo_fila": tem_gargalo_fila,
    }


def analisar_persistencia_processos(ranking, estado_streaks=None):
    p_cfg = CPU_CONFIG["PROCESSOS"]
    estado_streaks = garantir_estado_streaks(estado_streaks)
    streaks_proc = estado_streaks["processos"]

    melhor_por_nome = {}
    for item in ranking or []:
        nome = str(item.get("processo") or item.get("nome") or "").strip()
        if not nome:
            continue
        uso = limitar_pct(item.get("uso", 0))
        atual = melhor_por_nome.get(nome)
        if atual is None or uso > atual["uso"]:
            melhor_por_nome[nome] = {
                "pid": item.get("pid"),
                "processo": nome,
                "uso": uso,
                "nucleo": item.get("nucleo") or "N/D",
            }

    nomes_todos = set(streaks_proc.keys()) | set(melhor_por_nome.keys())
    classificacao = {}
    for nome in nomes_todos:
        uso = melhor_por_nome[nome]["uso"] if nome in melhor_por_nome else Decimal("0.00")
        ant = streaks_proc.get(nome, {"seq_atencao": 0, "seq_critico": 0})
        seq_atencao = ant.get("seq_atencao", 0) + 1 if uso >= p_cfg["ATENCAO_USO_MIN_X1"] else 0
        seq_critico = ant.get("seq_critico", 0) + 1 if uso >= p_cfg["CRITICO_USO_MIN_X2"] else 0

        if seq_atencao == 0 and seq_critico == 0:
            streaks_proc.pop(nome, None)
        else:
            streaks_proc[nome] = {"seq_atencao": seq_atencao, "seq_critico": seq_critico}

        if seq_critico >= p_cfg["CRITICO_CONSECUTIVAS_Y2"]:
            nivel = "critico"
            tag = "Processo crítico persistente"
            recomendacao = (
                f"Consumo >= {int(p_cfg['CRITICO_USO_MIN_X2'])}% mantido por {seq_critico} leituras consecutivas"
                " — investigar possível anomalia ou gargalo."
            )
            seq_efetiva = seq_critico
        elif seq_atencao >= p_cfg["ATENCAO_CONSECUTIVAS_Y1"]:
            nivel = "alerta"
            tag = "Processo em uso elevado prolongado"
            recomendacao = (
                f"Consumo >= {int(p_cfg['ATENCAO_USO_MIN_X1'])}% mantido por {seq_atencao} leituras consecutivas"
                " — verificar se o comportamento é esperado."
            )
            seq_efetiva = seq_atencao
        else:
            nivel = "normal"
            tag = None
            recomendacao = None
            seq_efetiva = seq_atencao

        classificacao[nome] = {
            "nivel": nivel,
            "tag": tag,
            "recomendacao": recomendacao,
            "sequencia_consecutiva": seq_efetiva,
            "seq_atencao": seq_atencao,
            "seq_critico": seq_critico,
        }

    ranking_ordenado = sorted(ranking or [], key=lambda item: limitar_pct(item.get("uso", 0)), reverse=True)
    top_enriquecido = []
    for item in ranking_ordenado[:LIMITE_PROCESSOS]:
        nome = str(item.get("processo") or item.get("nome") or "").strip()
        info = classificacao.get(nome, {
            "nivel": "normal",
            "tag": None,
            "recomendacao": None,
            "sequencia_consecutiva": 0,
            "seq_atencao": 0,
            "seq_critico": 0,
        })
        top_enriquecido.append({
            "pid": item.get("pid"),
            "processo": nome or f"pid_{item.get('pid')}",
            "uso": limitar_pct(item.get("uso", 0)),
            "nucleo": item.get("nucleo") or "N/D",
            "nivel": info["nivel"],
            "tag": info["tag"],
            "recomendacao": info["recomendacao"],
            "sequencia_consecutiva": info["sequencia_consecutiva"],
            "seq_atencao": info["seq_atencao"],
            "seq_critico": info["seq_critico"],
        })

    peso = {"critico": 2, "alerta": 1, "normal": 0}
    persistentes = []
    for nome, rep in melhor_por_nome.items():
        info = classificacao.get(nome)
        if info and info["tag"] is not None:
            persistentes.append({
                "pid": rep["pid"],
                "processo": nome,
                "uso": rep["uso"],
                "nucleo": rep["nucleo"],
                "nivel": info["nivel"],
                "tag": info["tag"],
                "recomendacao": info["recomendacao"],
                "sequencia_consecutiva": info["sequencia_consecutiva"],
                "seq_atencao": info["seq_atencao"],
                "seq_critico": info["seq_critico"],
            })

    persistentes.sort(key=lambda item: (peso[item["nivel"]], item["uso"]), reverse=True)
    return top_enriquecido, persistentes


def coletar_metricas(hardware, estado_streaks=None):
    hardware = hardware or {}
    estado_streaks = garantir_estado_streaks(estado_streaks)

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
    leituras_percpu = p.cpu_percent(interval=None, percpu=True) or []
    total_nucleos = len(leituras_percpu) or int(hardware.get("logicos") or NUM_CPUS_LOGICOS or 1)
    rotulos_nucleos = gerar_rotulos_nucleos(len(leituras_percpu))
    uso_nucleos = {
        rotulo: limitar_pct(v)
        for rotulo, v in zip(rotulos_nucleos, leituras_percpu)
    }

    indices_nucleos_acima_80 = [
        idx for idx, val in enumerate(uso_nucleos.values()) if val >= LIMIAR_NUCLEO_ALTO
    ]
    nucleos_alta = len(indices_nucleos_acima_80)
    nucleo_isolado_rotulo = (
        rotulos_nucleos[indices_nucleos_acima_80[0]]
        if len(indices_nucleos_acima_80) == 1 and indices_nucleos_acima_80[0] < len(rotulos_nucleos)
        else None
    )
    pico_nucleo = max(uso_nucleos.items(), key=lambda x: x[1]) if uso_nucleos else ("N/D", Decimal("0.00"))

    freq_ghz, freq_pct, freq_relativa_pct = None, None, None
    try:
        f = p.cpu_freq()
        if f and f.current and f.current > 0:
            freq_ghz = arredondar(Decimal(str(f.current)) / Decimal("1000"))
            max_ref = hardware.get("max_ghz") or (
                arredondar(Decimal(str(f.max)) / Decimal("1000")) if f.max else None
            )
            if max_ref and max_ref > 0:
                rel = (freq_ghz / max_ref) * Decimal("100")
                freq_pct = limitar_pct(rel)
                freq_relativa_pct = limitar_intervalo(rel, 0.0, 120.0)
    except (p.Error, AttributeError):
        pass

    load_1m = obter_load_1m()
    avaliacao = avaliar_estado_cpu(
        cpu_geral,
        freq_relativa_pct,
        nucleos_alta,
        total_nucleos,
        estado_streaks=estado_streaks,
        load_1m=load_1m,
        nucleo_isolado_rotulo=nucleo_isolado_rotulo,
    )
    cpu_discretizacao = avaliacao["cpu_discretizacao"]
    nucleos_alta_crit, nucleos_alta_pct = classificar_nucleos_alta(
        nucleos_alta,
        total_nucleos,
        nucleo_isolado_ativo=avaliacao["nucleo_isolado_ativo"],
    )

    ranking = []
    for proc, nome in processos:
        try:
            uso = limitar_pct(proc.cpu_percent(interval=None) / max(1, total_nucleos))
            ranking.append({
                "pid": proc.pid,
                "processo": nome,
                "uso": uso,
                "nucleo": obter_nucleo(proc, total_nucleos),
            })
        except (p.NoSuchProcess, p.AccessDenied):
            continue

    ranking.sort(key=lambda item: item["uso"], reverse=True)
    top, processos_persistentes = analisar_persistencia_processos(ranking, estado_streaks)
    processo_lider = top[0] if top else None
    pico_cpu_ativo = cpu_geral > CPU_CONFIG["LIMIAR_PICO_CPU_PCT"]

    return {
        "cpu_geral": cpu_geral,
        "cpu_discretizacao": cpu_discretizacao,
        "capturas_zero_consecutivas": estado_streaks["zero"],
        "capturas_criticas_consecutivas": estado_streaks["critico"],
        "uso_nucleos": uso_nucleos,
        "total_nucleos": total_nucleos,
        "indices_nucleos_acima_80": indices_nucleos_acima_80,
        "nucleo_isolado_rotulo": nucleo_isolado_rotulo,
        "nucleos_alta": nucleos_alta,
        "nucleos_alta_pct": nucleos_alta_pct,
        "nucleos_alta_criticidade": nucleos_alta_crit,
        "pico_nucleo": pico_nucleo,
        "freq_ghz": freq_ghz,
        "freq_base_ghz": hardware.get("base_ghz"),
        "freq_max_ghz": hardware.get("max_ghz"),
        "freq_pct": freq_pct,
        "freq_relativa_pct": freq_relativa_pct,
        "load_1m": load_1m,
        "pico_cpu_ativo": pico_cpu_ativo,
        "processo_lider": processo_lider,
        "condicao": avaliacao["tag_principal"],
        "condicao_subtitulo": avaliacao["resumo_curto"],
        "condicao_criticidade": avaliacao["criticidade"],
        "discretizacao_nivel": avaliacao["nivel"],
        "discretizacao_status": avaliacao["status"],
        "discretizacao_tags": avaliacao["tags"],
        "discretizacao_alertas": avaliacao["alertas"],
        "discretizacao_sequencias": avaliacao["sequencias"],
        "total_processos": len(p.pids()),
        "processos": top,
        "processos_persistentes": processos_persistentes,
    }


_TRADUCAO_ACENTOS = str.maketrans(
    "áàâãäéèêëíìîïóòôõöúùûüç",
    "aaaaaeeeeiiiiooooouuuuc",
)


def normalizar_nome_componente(nome):
    return " ".join(str(nome or "").strip().lower().translate(_TRADUCAO_ACENTOS).split())


def chave_canonica_componente(nome):
    norm = normalizar_nome_componente(nome)
    if norm.startswith("nucleo c"):
        sufixo = norm[len("nucleo c"):]
        if sufixo.isdigit():
            return f"nucleo:{int(sufixo)}"
    return norm


def montar_especificacao_cpu_detalhada(hardware=None, total_nucleos=None):
    regras_cpu = CPU_CONFIG["CPU"]
    regras_proc = CPU_CONFIG["PROCESSOS"]
    hw = hardware or {}

    try:
        n_cores = max(1, int(total_nucleos or hw.get("logicos") or NUM_CPUS_LOGICOS or 1))
    except (TypeError, ValueError):
        n_cores = max(1, NUM_CPUS_LOGICOS)

    max_ghz = None
    if hw.get("max_ghz") is not None:
        try:
            tmp_max = Decimal(str(hw["max_ghz"]))
            if tmp_max.is_finite() and tmp_max > Decimal("0.00"):
                max_ghz = arredondar(tmp_max)
        except (ValueError, TypeError, ArithmeticError):
            max_ghz = None

    if max_ghz is not None and max_ghz >= Decimal("0.50"):
        f_baixa_max = arredondar((max_ghz * regras_cpu["FREQ_BAIXA_REL_MAX"]) / Decimal("100"))
        f_alta_min = arredondar((max_ghz * regras_cpu["REGRA_A_FREQ_REL_MIN"]) / Decimal("100"))
        teto_freq = max(Decimal("20.00"), arredondar(max_ghz * Decimal("2")))
        faixas_freq = [
            (Decimal("0.00"), arredondar(f_baixa_max - CENTESIMO), "BAIXO"),
            (f_baixa_max, arredondar(f_alta_min - CENTESIMO), "MEDIO"),
            (f_alta_min, teto_freq, "ALTO"),
        ]
    else:
        faixas_freq = [
            (Decimal("0.00"), Decimal("1.99"), "BAIXO"),
            (Decimal("2.00"), Decimal("3.50"), "MEDIO"),
            (Decimal("3.51"), Decimal("20.00"), "ALTO"),
        ]

    faixas_uso_freq = [
        (Decimal("0.00"), arredondar(regras_cpu["FREQ_BAIXA_REL_MAX"] - CENTESIMO), "BAIXO"),
        (regras_cpu["FREQ_BAIXA_REL_MAX"], arredondar(regras_cpu["REGRA_A_FREQ_REL_MIN"] - CENTESIMO), "MEDIO"),
        (regras_cpu["REGRA_A_FREQ_REL_MIN"], Decimal("100.00"), "ALTO"),
    ]

    faixas_pct_nucleos_alta = [
        (Decimal("0.00"), arredondar(regras_cpu["CARGA_ELEVADA_NUCLEOS_80_MIN"] - CENTESIMO), "BAIXO"),
        (regras_cpu["CARGA_ELEVADA_NUCLEOS_80_MIN"], arredondar(regras_cpu["REGRA_A_NUCLEOS_80_MIN"] - CENTESIMO), "ALTO"),
        (regras_cpu["REGRA_A_NUCLEOS_80_MIN"], Decimal("100.00"), "CRITICO"),
    ]

    lim_alerta = (n_cores * int(regras_cpu["CARGA_ELEVADA_NUCLEOS_80_MIN"]) + 99) // 100
    lim_crit = (n_cores * int(regras_cpu["REGRA_A_NUCLEOS_80_MIN"]) + 99) // 100
    teto_nucleos = arredondar(max(256, n_cores))
    if lim_alerta < lim_crit:
        faixas_nucleos_alta = [
            (Decimal("0.00"), arredondar(Decimal(lim_alerta) - CENTESIMO), "BAIXO"),
            (arredondar(lim_alerta), arredondar(Decimal(lim_crit) - CENTESIMO), "ALTO"),
            (arredondar(lim_crit), teto_nucleos, "CRITICO"),
        ]
    else:
        faixas_nucleos_alta = [
            (Decimal("0.00"), arredondar(Decimal(lim_crit) - CENTESIMO), "BAIXO"),
            (arredondar(lim_crit), teto_nucleos, "CRITICO"),
        ]

    teto_load = arredondar(max(99999, n_cores * 10))
    faixas_load = [
        (Decimal("0.00"), arredondar(n_cores), "BAIXO"),
        (arredondar(Decimal(n_cores) + CENTESIMO), teto_load, "CRITICO"),
    ]

    faixas_nucleo_individual = [
        (Decimal("0.00"), arredondar(regras_cpu["NORMAL_USO_MAX"] - CENTESIMO), "BAIXO"),
        (regras_cpu["NORMAL_USO_MAX"], arredondar(CPU_CONFIG["LIMIAR_NUCLEO_ALTO_PCT"] - CENTESIMO), "MEDIO"),
        (CPU_CONFIG["LIMIAR_NUCLEO_ALTO_PCT"], arredondar(regras_cpu["REGRA_A_USO_MIN"] - CENTESIMO), "ALTO"),
        (regras_cpu["REGRA_A_USO_MIN"], Decimal("100.00"), "CRITICO"),
    ]

    faixas_processo = [
        (Decimal("0.00"), arredondar(regras_proc["ATENCAO_USO_MIN_X1"] - CENTESIMO), "BAIXO"),
        (regras_proc["ATENCAO_USO_MIN_X1"], arredondar(regras_proc["CRITICO_USO_MIN_X2"] - CENTESIMO), "ALTO"),
        (regras_proc["CRITICO_USO_MIN_X2"], Decimal("100.00"), "CRITICO"),
    ]

    especificacao = [
        ("Frequência CPU", "GHz", faixas_freq),
        ("Uso de Frequência", "%", faixas_uso_freq),
        ("Núcleos em Alta", "un", faixas_nucleos_alta),
        ("Percentual Núcleos em Alta", "%", faixas_pct_nucleos_alta),
        ("Processos Ativos", "un", [(Decimal("0.00"), Decimal("99999.00"), "BAIXO")]),
        (
            "Processos Persistentes",
            "un",
            [(Decimal("0.00"), Decimal("0.99"), "BAIXO"), (Decimal("1.00"), Decimal("99999.00"), "ALTO")],
        ),
        ("Load 1m", "un", faixas_load),
    ]

    for rotulo in gerar_rotulos_nucleos(n_cores):
        especificacao.append((f"Núcleo {rotulo}", "%", faixas_nucleo_individual))

    for idx in range(1, LIMITE_PROCESSOS + 1):
        especificacao.append((f"Top Processo {idx:02d}", "%", faixas_processo))

    return especificacao


def garantir_componentes_cpu_detalhada(hardware=None, total_nucleos=None, conexao=None):
    conexao_interna = conexao is None
    conn = conexao if conexao is not None else mysql.connect(**DB_CONFIG)
    cursor = None
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT servidor.id AS id_servidor
            FROM servidor
            JOIN equipamento ON equipamento.id = servidor.id_equipamento
            WHERE equipamento.numero_serie = %s
            LIMIT 1
            """,
            (NUMERO_SERIE,),
        )
        srv = cursor.fetchone()
        if not srv:
            return None
        id_servidor = int(srv["id_servidor"])

        cursor.execute("SELECT id FROM tipo_componente WHERE nome = 'CPU_DETALHADA' LIMIT 1")
        tipo_row = cursor.fetchone()
        if tipo_row:
            id_tipo = int(tipo_row["id"])
        else:
            cursor.execute("INSERT INTO tipo_componente (nome) VALUES ('CPU_DETALHADA')")
            id_tipo = int(cursor.lastrowid)

        cursor.execute("SELECT id, nivel FROM alerta ORDER BY id")
        alertas_por_nivel = {}
        for row in cursor.fetchall():
            nivel = str(row["nivel"] or "").strip().upper()
            if nivel and nivel not in alertas_por_nivel:
                alertas_por_nivel[nivel] = int(row["id"])
        for nivel in ("BAIXO", "MEDIO", "ALTO", "CRITICO"):
            if nivel not in alertas_por_nivel:
                cursor.execute("INSERT INTO alerta (nivel, status) VALUES (%s, 'ABERTO')", (nivel,))
                alertas_por_nivel[nivel] = int(cursor.lastrowid)

        cursor.execute(
            """
            SELECT id, nome, status
            FROM componente
            WHERE id_servidor = %s AND id_tipo = %s
            ORDER BY id
            """,
            (id_servidor, id_tipo),
        )
        existentes = {}
        for row in cursor.fetchall():
            chave = chave_canonica_componente(row["nome"])
            if chave not in existentes:
                existentes[chave] = {
                    "id": int(row["id"]),
                    "nome": row["nome"],
                    "status": str(row["status"] or "").strip().upper(),
                }

        especificacao = montar_especificacao_cpu_detalhada(hardware, total_nucleos)
        componentes_criados = 0
        limites_atualizados = 0

        for nome, unidade, faixas in especificacao:
            chave = chave_canonica_componente(nome)
            comp = existentes.get(chave)
            if comp is None:
                cursor.execute(
                    """
                    INSERT INTO componente (nome, unidade_medida, status, id_servidor, id_tipo)
                    VALUES (%s, %s, 'ATIVO', %s, %s)
                    """,
                    (nome, unidade, id_servidor, id_tipo),
                )
                id_comp = int(cursor.lastrowid)
                existentes[chave] = {"id": id_comp, "nome": nome, "status": "ATIVO"}
                componentes_criados += 1
            else:
                if comp["status"] != "ATIVO":
                    continue
                id_comp = comp["id"]

            cursor.execute(
                """
                SELECT valor_minimo, valor_maximo, criticidade
                FROM parametro_limite
                WHERE id_componente = %s AND ativo = 1
                ORDER BY valor_minimo, id
                """,
                (id_comp,),
            )
            atuais = [
                (
                    arredondar(r["valor_minimo"]),
                    arredondar(r["valor_maximo"]),
                    str(r["criticidade"] or "").strip().upper(),
                )
                for r in cursor.fetchall()
            ]
            esperadas = [
                (arredondar(vmin), arredondar(vmax), str(crit).strip().upper())
                for vmin, vmax, crit in faixas
            ]

            if atuais != esperadas:
                if atuais:
                    cursor.execute(
                        "UPDATE parametro_limite SET ativo = 0 WHERE id_componente = %s AND ativo = 1",
                        (id_comp,),
                    )
                cursor.executemany(
                    """
                    INSERT INTO parametro_limite (valor_minimo, valor_maximo, criticidade, id_componente, alertaId, ativo)
                    VALUES (%s, %s, %s, %s, %s, 1)
                    """,
                    [
                        (vmin, vmax, crit, id_comp, alertas_por_nivel[crit])
                        for vmin, vmax, crit in esperadas
                    ],
                )
                limites_atualizados += 1

        conn.commit()
        try:
            n_cores = max(1, int(total_nucleos or (hardware or {}).get("logicos") or NUM_CPUS_LOGICOS or 1))
        except (TypeError, ValueError):
            n_cores = max(1, NUM_CPUS_LOGICOS)

        return {
            "componentes_criados": componentes_criados,
            "limites_atualizados": limites_atualizados,
            "total_nucleos": n_cores,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        if conexao_interna:
            conn.close()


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

    cpu_geral = dados.get("cpu_geral", Decimal("0.00"))
    nucleos_alta = dados.get("nucleos_alta", 0)
    nucleos_alta_pct = dados.get("nucleos_alta_pct", Decimal("0.00"))
    total_processos = dados.get("total_processos", 0)
    total_nucleos = dados.get("total_nucleos") or (hardware.get("logicos") if hardware else None) or NUM_CPUS_LOGICOS

    mapa = {
        "processador": cpu_geral,
        "núcleos em alta": arredondar(nucleos_alta),
        "nucleos em alta": arredondar(nucleos_alta),
        "percentual núcleos em alta": nucleos_alta_pct,
        "percentual nucleos em alta": nucleos_alta_pct,
        "processos ativos": arredondar(total_processos),
        "processos persistentes": arredondar(len(dados.get("processos_persistentes") or [])),
    }
    if dados.get("freq_ghz") is not None:
        mapa["frequência cpu"] = mapa["frequencia cpu"] = dados["freq_ghz"]
    if dados.get("freq_pct") is not None:
        mapa["uso de frequência"] = mapa["uso de frequencia"] = dados["freq_pct"]
    if dados.get("load_1m") is not None:
        mapa["load 1m"] = mapa["fila de execução"] = mapa["fila de execucao"] = dados["load_1m"]
    for nucleo, val in (dados.get("uso_nucleos") or {}).items():
        nuc_lower = nucleo.lower()
        mapa[f"núcleo {nuc_lower}"] = mapa[f"nucleo {nuc_lower}"] = val
        if len(nuc_lower) == 4 and nuc_lower.startswith("c0"):
            alias_2d = f"c{nuc_lower[2:]}"
            mapa.setdefault(f"núcleo {alias_2d}", val)
            mapa.setdefault(f"nucleo {alias_2d}", val)

    top_procs = dados.get("processos", [])
    mapa_meta = {}
    if hardware:
        mapa_meta["processador"] = (
            (hardware.get("modelo") or "Processador não identificado")[:80],
            f"{hardware.get('fisicos') or NUM_CPUS_FISICOS}F/{hardware.get('logicos') or total_nucleos}L",
            hardware.get("max_ghz"),
        )
        mapa_meta["frequência cpu"] = mapa_meta["frequencia cpu"] = (
            None,
            None,
            hardware.get("max_ghz"),
        )
    mapa_meta["núcleos em alta"] = mapa_meta["nucleos em alta"] = (
        None,
        None,
        arredondar(total_nucleos),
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
            valor = cpu_geral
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
    estado_streaks = criar_estado_streaks()
    nucleos_sincronizados = None
    trava, parar, fila = threading.Lock(), threading.Event(), Queue()
    trabalhador = threading.Thread(target=processar_relatorios, args=(fila, hardware))
    agendador = threading.Thread(target=agendar_relatorios, args=(parar, trava, janela, fila))
    trabalhador.start()
    agendador.start()

    while True:
        try:
            inicio = time.monotonic()
            dados = coletar_metricas(hardware, estado_streaks)
            total_nucleos_ativos = dados.get("total_nucleos") or hardware["logicos"]
            if nucleos_sincronizados != total_nucleos_ativos:
                resumo_sync = garantir_componentes_cpu_detalhada(hardware, total_nucleos_ativos)
                if resumo_sync is not None:
                    nucleos_sincronizados = total_nucleos_ativos
                    if resumo_sync["componentes_criados"] or resumo_sync["limites_atualizados"]:
                        print(
                            f"Sincronização CPU_DETALHADA ({total_nucleos_ativos} núcleos): "
                            f"+{resumo_sync['componentes_criados']} componente(s), "
                            f"{resumo_sync['limites_atualizados']} faixa(s) alinhada(s)."
                        )
            capturas, momento = salvar_capturas(dados, hardware)
            criticidade_bd = next(
                (c[4] for c in capturas if c[3].strip().lower() == "processador"),
                capturas[0][4],
            )
            cpu_status = dados["cpu_discretizacao"]
            pico_n, pico_v = dados["pico_nucleo"]
            tags_txt = ", ".join(t["texto"] for t in dados.get("discretizacao_tags", [])) or cpu_status
            load_txt = f" | Load 1m: {dados['load_1m']}" if dados.get("load_1m") is not None else ""
            lider = dados.get("processo_lider")
            pico_txt = (
                f" | Pico >80% líder: {lider['processo']} ({lider['uso']}% - {lider['nucleo']})"
                if dados.get("pico_cpu_ativo") and lider
                else ""
            )

            print(f"\n[{momento.strftime('%Y-%m-%d %H:%M:%S')}] Captura salva ({len(capturas)} métricas no banco):")
            print(
                f"  CPU: {dados['cpu_geral']}% [{cpu_status} | BD: {criticidade_bd}]"
                f" | Núcleos >=80%: {dados['nucleos_alta']}/{total_nucleos_ativos}"
                f" ({dados['nucleos_alta_pct']}% - {dados['nucleos_alta_criticidade']})"
                f" | Pico: {pico_n} ({pico_v}%){load_txt}{pico_txt}"
            )
            print(
                f"  Frequência: {dados['freq_ghz']} GHz ({dados['freq_pct']}%)"
                f" | Condição [{dados['condicao_criticidade']}]: {dados['condicao']} ({dados['condicao_subtitulo']})"
            )
            print(f"  Discretização: {tags_txt}")
            print(
                f"  Processos: {len(dados['processos'])} / {dados['total_processos']}"
                f" | Persistentes: {len(dados.get('processos_persistentes', []))}"
            )
            for idx, pr in enumerate(dados["processos"], start=1):
                tag_proc = f" [{pr['tag']}]" if pr.get("tag") else ""
                print(f"    {idx:02d} | {pr['processo']} | {pr['uso']}% | {pr['nucleo']}{tag_proc}")

            registro = {
                "horario": momento.strftime("%d/%m/%Y %H:%M:%S"),
                "cpu_geral": float(dados["cpu_geral"]),
                "criticidade": cpu_status,
                "criticidade_bd": criticidade_bd,
                "cpu_discretizacao": cpu_status,
                "capturas_zero_consecutivas": dados["capturas_zero_consecutivas"],
                "capturas_criticas_consecutivas": dados["capturas_criticas_consecutivas"],
                "total_nucleos": total_nucleos_ativos,
                "nucleos_alta": dados["nucleos_alta"],
                "nucleos_alta_pct": float(dados["nucleos_alta_pct"]),
                "nucleos_alta_criticidade": dados["nucleos_alta_criticidade"],
                "freq_ghz": float(dados["freq_ghz"]) if dados["freq_ghz"] is not None else None,
                "freq_relativa_pct": float(dados["freq_relativa_pct"]) if dados.get("freq_relativa_pct") is not None else None,
                "load_1m": float(dados["load_1m"]) if dados.get("load_1m") is not None else None,
                "pico_cpu_ativo": dados.get("pico_cpu_ativo", False),
                "total_processos": dados["total_processos"],
                "condicao": dados["condicao"],
                "condicao_subtitulo": dados["condicao_subtitulo"],
                "condicao_criticidade": dados["condicao_criticidade"],
                "discretizacao_nivel": dados.get("discretizacao_nivel"),
                "discretizacao_status": dados.get("discretizacao_status"),
                "discretizacao_tags": dados.get("discretizacao_tags", []),
                "processos": [
                    {**pr, "uso": float(pr["uso"])}
                    for pr in dados["processos"]
                ],
                "processos_persistentes": [
                    {**pr, "uso": float(pr["uso"])}
                    for pr in dados.get("processos_persistentes", [])
                ],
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

load_dotenv(Path(__file__).resolve().parent / ".env", override=True)
from datetime import datetime, timedelta
from statistics import mean
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import re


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


RELATORIO_ESTRESSE_HOST = os.environ.get("RELATORIO_ESTRESSE_HOST", "0.0.0.0").strip() or "0.0.0.0"
RELATORIO_ESTRESSE_PORT = int(os.environ.get("RELATORIO_ESTRESSE_PORT", "5051"))
CANAL_PADRAO_ESTRESSE = "relatorio-estresse"
LIMITE_PAYLOAD_ESTRESSE_BYTES = 2 * 1024 * 1024


def _fmt_num_pt(valor, casas=1):
    if valor is None or valor == "":
        return "N/D"
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return str(valor)
    if not math.isfinite(numero):
        return "N/D"
    texto = f"{numero:,.{casas}f}"
    return texto.replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_pct_pt(valor, casas=1):
    formatado = _fmt_num_pt(valor, casas)
    return "N/D" if formatado == "N/D" else f"{formatado}%"


def resolver_canal_relatorio_estresse(cliente):
    from slack_sdk.errors import SlackApiError

    valor = (
        os.environ.get("SLACK_CHANNEL_RELATORIO_ESTRESSE", "").strip()
        or os.environ.get("SLACK_CHANNEL_ESTRESSE", "").strip()
    )
    if re.fullmatch(r"[CGD][A-Z0-9]+", valor):
        return valor

    nome_alvo = (
        valor
        or os.environ.get("SLACK_CHANNEL_RELATORIO_ESTRESSE_NOME", CANAL_PADRAO_ESTRESSE)
    ).strip().lstrip("#").lower()

    if not nome_alvo:
        nome_alvo = CANAL_PADRAO_ESTRESSE

    cursor = None
    try:
        while True:
            resposta = cliente.conversations_list(
                types="public_channel,private_channel",
                exclude_archived=True,
                limit=200,
                cursor=cursor,
            )
            for canal in resposta.get("channels") or []:
                if str(canal.get("name") or "").strip().lower() == nome_alvo:
                    return canal["id"]
            cursor = (resposta.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except SlackApiError as erro:
        raise RuntimeError(
            f"Não foi possível consultar os canais do Slack para localizar #{nome_alvo}: {erro}. "
            "Configure SLACK_CHANNEL_RELATORIO_ESTRESSE com o ID do canal #relatorio-estresse no .env "
            "ou garanta que o bot tenha as permissões channels:read/groups:read e esteja no canal."
        ) from erro

    raise RuntimeError(
        f"Canal #{nome_alvo} não encontrado no workspace do Slack. "
        "Configure SLACK_CHANNEL_RELATORIO_ESTRESSE com o ID do canal #relatorio-estresse no .env "
        "ou adicione o bot ao canal #relatorio-estresse."
    )


def gerar_relatorio_estresse_pdf(dados):
    if not isinstance(dados, dict):
        raise ValueError("Payload inválido: esperado um objeto JSON.")

    servidor = dados.get("servidor")
    if not isinstance(servidor, dict) or not str(servidor.get("hostname") or "").strip():
        raise ValueError("Informe os dados do servidor (hostname) para gerar o relatório.")

    modo = str(dados.get("modo") or "NVR").strip().upper()
    if modo not in ("NVR", "IA"):
        raise ValueError("Modo de simulação inválido; esperado 'NVR' ou 'IA'.")

    metricas = dados.get("metricas")
    if not isinstance(metricas, list) or not metricas:
        raise ValueError("Nenhuma métrica projetada foi enviada para o relatório.")

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    hostname = str(servidor.get("hostname")).strip()
    hostname_seguro = re.sub(r"[^\w.-]", "_", hostname)
    nome_arquivo = f"relatorio_estresse_{hostname_seguro}_{datetime.now():%Y%m%d_%H%M%S}.pdf"
    arquivo = io.BytesIO()

    doc = SimpleDocTemplate(
        arquivo,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"Relatório do Simulador de Estresse - {hostname}",
        author="Optikus",
    )

    estilos = getSampleStyleSheet()
    navy = colors.HexColor("#173d60")
    claro = colors.HexColor("#eef4fa")
    borda = colors.HexColor("#d4e0ec")

    estilo_titulo = ParagraphStyle(
        "TituloEstresse",
        parent=estilos["Title"],
        fontSize=16,
        leading=20,
        textColor=navy,
        spaceAfter=6,
    )
    estilo_sub = ParagraphStyle(
        "SubEstresse",
        parent=estilos["Heading2"],
        fontSize=12,
        leading=15,
        textColor=navy,
        spaceBefore=10,
        spaceAfter=6,
    )
    estilo_texto = ParagraphStyle(
        "TextoEstresse",
        parent=estilos["Normal"],
        fontSize=9.5,
        leading=13,
        textColor=colors.HexColor("#23364d"),
    )
    estilo_cel = ParagraphStyle(
        "CelulaEstresse",
        parent=estilo_texto,
        fontSize=8.5,
        leading=11,
    )
    estilo_cel_bold = ParagraphStyle(
        "CelulaEstresseBold",
        parent=estilo_cel,
        fontName="Helvetica-Bold",
        textColor=navy,
    )
    estilo_cab = ParagraphStyle(
        "CabecalhoEstresse",
        parent=estilo_cel,
        fontName="Helvetica-Bold",
        textColor=colors.white,
    )

    def p(texto, estilo=estilo_texto):
        return Paragraph(escape(str(texto)), estilo)

    cenario = dados.get("cenario") if isinstance(dados.get("cenario"), dict) else {}
    resultado = dados.get("resultado") if isinstance(dados.get("resultado"), dict) else {}
    empresa = str(dados.get("empresa") or "N/D").strip()
    responsabilidade = str(servidor.get("responsabilidade") or ("Processamento de IA" if modo == "IA" else "NVR")).strip()
    modelo = str(servidor.get("modelo") or "").strip()
    solicitante = str(dados.get("solicitante") or "").strip()
    gerado_em = str(dados.get("gerado_em") or "").strip()
    if gerado_em:
        try:
            dt = datetime.fromisoformat(gerado_em.replace("Z", "+00:00"))
            gerado_txt = dt.astimezone().strftime("%d/%m/%Y %H:%M:%S")
        except ValueError:
            gerado_txt = gerado_em
    else:
        gerado_txt = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    status_geral = str(resultado.get("status_label") or resultado.get("status") or "N/D")
    gargalo = str(resultado.get("gargalo") or "N/D")

    elementos = [
        p(f"RELATÓRIO DO SIMULADOR DE ESTRESSE - {hostname}", estilo_titulo),
        Spacer(1, 4),
    ]

    # 1. Identificação do cenário
    elementos.append(p("1. Identificação do cenário", estilo_sub))
    linhas_id = [
        [p("Campo", estilo_cab), p("Informação", estilo_cab)],
        [p("Empresa", estilo_cel_bold), p(empresa, estilo_cel)],
        [p("Servidor de referência", estilo_cel_bold), p(hostname, estilo_cel)],
        [p("Modo / Responsabilidade", estilo_cel_bold), p(f"{modo} ({responsabilidade})", estilo_cel)],
    ]
    if modelo:
        linhas_id.append([p("Modelo do servidor", estilo_cel_bold), p(modelo, estilo_cel)])
    if solicitante:
        linhas_id.append([p("Solicitante", estilo_cel_bold), p(solicitante, estilo_cel)])
    linhas_id.extend([
        [p("Gerado em", estilo_cel_bold), p(gerado_txt, estilo_cel)],
        [p("Status geral projetado", estilo_cel_bold), p(status_geral, estilo_cel)],
        [p("Gargalo principal", estilo_cel_bold), p(gargalo, estilo_cel)],
    ])
    t_id = Table(linhas_id, colWidths=[52 * mm, 126 * mm], repeatRows=1)
    t_id.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, claro]),
        ("GRID", (0, 0), (-1, -1), 0.4, borda),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    elementos.extend([t_id, Spacer(1, 10)])

    # 2. Configuração da operação projetada
    elementos.append(p("2. Configuração da operação projetada", estilo_sub))
    if modo == "IA":
        linhas_cen = [
            [p("Parâmetro", estilo_cab), p("Valor", estilo_cab)],
            [p("Equipamentos equivalentes", estilo_cel_bold), p(_fmt_num_pt(cenario.get("equipamentos"), 0), estilo_cel)],
            [p("Taxa atual por equipamento", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('taxa_atual_pessoas_min'), 0)} pessoas/min", estilo_cel)],
            [p("Taxa adicional por equipamento", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('taxa_adicional_pessoas_min'), 0)} pessoas/min", estilo_cel)],
            [p("Taxa projetada por equipamento", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('taxa_projetada_pessoas_min'), 0)} pessoas/min", estilo_cel)],
            [p("Taxa projetada no conjunto", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('taxa_projetada_total_pessoas_min'), 0)} pessoas/min", estilo_cel)],
            [p("Benchmark por equipamento", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('benchmark_pessoas_min'), 0)} pessoas/min", estilo_cel)],
            [p("Benchmark no conjunto", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('benchmark_total_pessoas_min'), 0)} pessoas/min", estilo_cel)],
            [p("Retenção de artefatos de IA", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('retencao_dias'), 0)} dias", estilo_cel)],
            [p("CPU total / RAM / Disco IA", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('cpu_cores_total'), 0)} núcleos · {_fmt_num_pt(cenario.get('ram_total_gb'), 0)} GB · {_fmt_num_pt(cenario.get('armazenamento_total_tb'), 2)} TB", estilo_cel)],
            [p("Margem de segurança", estilo_cel_bold), p(_fmt_pct_pt(cenario.get("margem_seguranca_pct"), 1), estilo_cel)],
            [p("Fonte do benchmark", estilo_cel_bold), p(cenario.get("fonte_benchmark") or "N/D", estilo_cel)],
        ]
    else:
        canais_por_eq = cenario.get("canais_nominais_por_equipamento")
        canais_totais = cenario.get("canais_nominais_totais")
        canais_disp = cenario.get("canais_disponiveis")
        linhas_cen = [
            [p("Parâmetro", estilo_cab), p("Valor", estilo_cab)],
            [p("Equipamentos equivalentes", estilo_cel_bold), p(_fmt_num_pt(cenario.get("equipamentos"), 0), estilo_cel)],
            [p("Câmeras por equipamento (atual / adicional / projetado)", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('cameras_atuais_por_equipamento'), 0)} / +{_fmt_num_pt(cenario.get('cameras_adicionais_por_equipamento'), 0)} / {_fmt_num_pt(cenario.get('cameras_projetadas_por_equipamento'), 0)}", estilo_cel)],
            [p("Câmeras projetadas no conjunto", estilo_cel_bold), p(_fmt_num_pt(cenario.get("cameras_projetadas_totais"), 0), estilo_cel)],
            [p("Capacidade nominal de canais IP", estilo_cel_bold), p(f"{_fmt_num_pt(canais_totais, 0)} canais ({_fmt_num_pt(canais_por_eq, 0)}/equip.) · Disponíveis: {_fmt_num_pt(canais_disp, 0)}", estilo_cel)],
            [p("Operadores por equipamento (atual / adicional / projetado)", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('operadores_atuais_por_equipamento'), 0)} / +{_fmt_num_pt(cenario.get('operadores_adicionais_por_equipamento'), 0)} / {_fmt_num_pt(cenario.get('operadores_projetados_por_equipamento'), 0)}", estilo_cel)],
            [p("Operadores projetados no conjunto", estilo_cel_bold), p(_fmt_num_pt(cenario.get("operadores_projetados_totais"), 0), estilo_cel)],
            [p("Perfil de hardware", estilo_cel_bold), p(f"CPU {_fmt_num_pt(cenario.get('cpu_cores_total'), 0)} núcleos · RAM {_fmt_num_pt(cenario.get('ram_total_gb'), 0)} GB · Disco {_fmt_num_pt(cenario.get('armazenamento_total_tb'), 2)} TB", estilo_cel)],
            [p("Rede RX / TX · Retenção · Margem", estilo_cel_bold), p(f"{_fmt_num_pt(cenario.get('rede_rx_mbps'), 0)} / {_fmt_num_pt(cenario.get('rede_tx_mbps'), 0)} Mbps · {_fmt_num_pt(cenario.get('retencao_dias'), 0)} dias · {_fmt_pct_pt(cenario.get('margem_seguranca_pct'), 1)}", estilo_cel)],
            [p("Fonte do benchmark", estilo_cel_bold), p(cenario.get("fonte_benchmark") or "N/D", estilo_cel)],
        ]
    t_cen = Table(linhas_cen, colWidths=[64 * mm, 114 * mm], repeatRows=1)
    t_cen.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, claro]),
        ("GRID", (0, 0), (-1, -1), 0.4, borda),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    elementos.extend([t_cen, Spacer(1, 10)])

    # 3. Resultados por componente
    elementos.append(p("3. Resultados por componente (Atual x Projetado)", estilo_sub))
    linhas_met = [[
        p("Componente", estilo_cab),
        p("Atual", estilo_cab),
        p("Projetado", estilo_cab),
        p("Alerta", estilo_cab),
        p("Crítico", estilo_cab),
        p("Capac./Equip.", estilo_cab),
        p("Status", estilo_cab),
        p("Detalhes", estilo_cab),
    ]]
    for m in metricas:
        if not isinstance(m, dict):
            continue
        cap_val = m.get("capacidade")
        cap_un = str(m.get("unidade_capacidade") or ("pessoas/min" if modo == "IA" else "câmeras")).strip()
        cap_txt = f"{_fmt_num_pt(cap_val, 1 if modo == 'IA' else 0)} {cap_un}" if cap_val is not None else "N/D"
        linhas_met.append([
            p(m.get("rotulo") or m.get("chave") or "N/D", estilo_cel_bold),
            p(_fmt_pct_pt(m.get("atual"), 1), estilo_cel),
            p(_fmt_pct_pt(m.get("projetado"), 1), estilo_cel),
            p(_fmt_pct_pt(m.get("limite_alerta"), 1), estilo_cel),
            p(_fmt_pct_pt(m.get("limite_critico"), 1), estilo_cel),
            p(cap_txt, estilo_cel),
            p(m.get("status_label") or m.get("status") or "N/D", estilo_cel),
            p(m.get("detalhe") or "-", estilo_cel),
        ])
    t_met = Table(
        linhas_met,
        colWidths=[25 * mm, 16 * mm, 18 * mm, 15 * mm, 15 * mm, 24 * mm, 22 * mm, 43 * mm],
        repeatRows=1,
    )
    t_met.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, claro]),
        ("GRID", (0, 0), (-1, -1), 0.4, borda),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 4),
    ]))
    elementos.extend([t_met, Spacer(1, 10)])

    # 4. Leitura do risco e dimensionamento
    elementos.append(p("4. Leitura do risco e dimensionamento", estilo_sub))
    diagnostico = resultado.get("diagnostico") or "Sem diagnóstico disponível."
    elementos.append(p(f"Diagnóstico: {diagnostico}", estilo_texto))
    elementos.append(Spacer(1, 4))

    if resultado.get("distribuicao"):
        elementos.append(p(f"Distribuição no conjunto: {resultado['distribuicao']}", estilo_texto))
        elementos.append(Spacer(1, 4))

    resumo_frota = []
    if resultado.get("equipamentos_necessarios") is not None:
        resumo_frota.append(f"Equipamentos necessários: {_fmt_num_pt(resultado.get('equipamentos_necessarios'), 0)}")
    if modo == "IA" and resultado.get("folga_operacional_pessoas_min") is not None:
        resumo_frota.append(f"Folga operacional do conjunto: {_fmt_num_pt(resultado.get('folga_operacional_pessoas_min'), 1)} pessoas/min")
    elif modo == "NVR":
        if resultado.get("capacidade_restante_cameras") is not None:
            resumo_frota.append(f"Capacidade restante: {_fmt_num_pt(resultado.get('capacidade_restante_cameras'), 0)} câmeras")
        if resultado.get("capacidade_operadores_conjunto") is not None:
            resumo_frota.append(f"Capacidade estimada no conjunto: {_fmt_num_pt(resultado.get('capacidade_operadores_conjunto'), 0)} operadores")
    if resumo_frota:
        elementos.append(p(" | ".join(resumo_frota), estilo_texto))
        elementos.append(Spacer(1, 4))

    expansoes = resultado.get("expansoes") if isinstance(resultado.get("expansoes"), list) else []
    if expansoes:
        itens_exp = ", ".join(
            f"{e.get('recurso')}: +{_fmt_num_pt(e.get('adicional'), 2)} {e.get('unidade') or ''}".strip()
            for e in expansoes
            if isinstance(e, dict)
        )
        elementos.append(p(f"Expansão de hardware estimada: {itens_exp}.", estilo_texto))
    elif resultado.get("resumo_expansao"):
        elementos.append(p(resultado["resumo_expansao"], estilo_texto))
    else:
        elementos.append(p("Não há expansão de hardware estimada para este cenário.", estilo_texto))
    elementos.append(Spacer(1, 10))

    # 5. Nota técnica
    elementos.append(p("5. Nota técnica", estilo_sub))
    elementos.append(
        p(
            "Este relatório reflete a última telemetria coletada para o servidor selecionado combinada "
            "ao perfil técnico e aos limites cadastrados no Optikus no momento da simulação.",
            estilo_texto,
        )
    )

    doc.build(elementos)
    arquivo.seek(0)
    return arquivo, nome_arquivo


def montar_comentario_slack_estresse(dados):
    servidor = dados.get("servidor") or {}
    cenario = dados.get("cenario") or {}
    resultado = dados.get("resultado") or {}
    modo = str(dados.get("modo") or "NVR").strip().upper()
    hostname = servidor.get("hostname") or "N/D"
    empresa = dados.get("empresa") or "N/D"
    status_label = resultado.get("status_label") or resultado.get("status") or "N/D"
    gargalo = resultado.get("gargalo") or "N/D"
    diagnostico = resultado.get("diagnostico") or ""

    if modo == "IA":
        carga_txt = (
            f"{_fmt_num_pt(cenario.get('taxa_projetada_total_pessoas_min'), 0)} pessoas/min "
            f"({_fmt_num_pt(cenario.get('equipamentos'), 0)} equip.)"
        )
    else:
        carga_txt = (
            f"{_fmt_num_pt(cenario.get('cameras_projetadas_totais'), 0)} câmeras · "
            f"{_fmt_num_pt(cenario.get('operadores_projetados_totais'), 0)} operadores "
            f"({_fmt_num_pt(cenario.get('equipamentos'), 0)} equip.)"
        )

    linhas = [
        f"*Relatório do Simulador de Estresse — {hostname}*",
        f"*Empresa:* {empresa} | *Modo:* {modo} | *Status:* {status_label}",
        f"*Operação projetada:* {carga_txt} | *Gargalo:* {gargalo}",
    ]
    if diagnostico:
        linhas.append(f"*Diagnóstico:* {diagnostico}")
    return "\n".join(linhas)


def enviar_relatorio_estresse_slack(dados):
    arquivo, nome_arquivo = gerar_relatorio_estresse_pdf(dados)
    try:
        token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("Configure SLACK_BOT_TOKEN no arquivo .env do coleta-dados-python.")

        from slack_sdk import WebClient
        from slack_sdk.errors import SlackApiError

        cliente = WebClient(token=token, timeout=30)
        canal_id = resolver_canal_relatorio_estresse(cliente)
        arquivo.seek(0)
        try:
            cliente.files_upload_v2(
                channel=canal_id,
                file=arquivo,
                filename=nome_arquivo,
                title=nome_arquivo,
                initial_comment=montar_comentario_slack_estresse(dados),
            )
        except SlackApiError as erro:
            raise RuntimeError(f"Falha ao enviar o PDF ao Slack: {erro}") from erro
    finally:
        arquivo.close()

    print(f"[RELATORIO-ESTRESSE] Relatório '{nome_arquivo}' enviado para o canal {canal_id} no Slack.")
    return {
        "ok": True,
        "mensagem": "Relatório enviado para o canal #relatorio-estresse no Slack.",
        "arquivo": nome_arquivo,
        "canal": canal_id,
    }


def criar_servidor_relatorio_estresse(host=None, port=None):
    host_bind = host if host is not None else RELATORIO_ESTRESSE_HOST
    porta_bind = int(RELATORIO_ESTRESSE_PORT if port is None else port)

    class RelatorioEstresseHandler(BaseHTTPRequestHandler):
        def _responder_json(self, status, payload):
            corpo = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(corpo)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self):
            caminho = self.path.split("?", 1)[0]
            if caminho == "/health":
                self._responder_json(200, {"ok": True, "servico": "relatorio-estresse"})
                return
            self._responder_json(404, {"ok": False, "erro": "Rota não encontrada."})

        def do_POST(self):
            caminho = self.path.split("?", 1)[0]
            if caminho != "/relatorio-estresse":
                self._responder_json(404, {"ok": False, "erro": "Rota não encontrada."})
                return

            try:
                tamanho = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._responder_json(400, {"ok": False, "erro": "Cabeçalho Content-Length inválido."})
                return

            if tamanho <= 0:
                self._responder_json(400, {"ok": False, "erro": "Corpo da requisição vazio."})
                return
            if tamanho > LIMITE_PAYLOAD_ESTRESSE_BYTES:
                self._responder_json(413, {"ok": False, "erro": "Payload acima do limite permitido."})
                return

            try:
                bruto = self.rfile.read(tamanho)
                dados = json.loads(bruto.decode("utf-8"))
                resultado = enviar_relatorio_estresse_slack(dados)
                self._responder_json(200, resultado)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as erro:
                self._responder_json(400, {"ok": False, "erro": str(erro)})
            except Exception as erro:
                print(f"[RELATORIO-ESTRESSE] Erro ao processar envio ao Slack: {erro}")
                self._responder_json(500, {"ok": False, "erro": str(erro)})

        def log_message(self, format, *args):
            print("[RELATORIO-ESTRESSE]", format % args)

    return ThreadingHTTPServer((host_bind, porta_bind), RelatorioEstresseHandler)


def iniciar_servidor_relatorio_estresse(host=None, port=None):
    servidor = criar_servidor_relatorio_estresse(host, port)
    endereco, porta = servidor.server_address
    print(f"[RELATORIO-ESTRESSE] Bot aguardando envios do Simulador de Estresse em http://{endereco}:{porta}/relatorio-estresse")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\n[RELATORIO-ESTRESSE] Serviço encerrado pelo usuário.")
    finally:
        servidor.server_close()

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
        for modo in ("--geral", "--cpu", "--relatorio-estresse"):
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
    elif sys.argv[1:] == ["--relatorio-estresse"]:
        iniciar_servidor_relatorio_estresse()
    elif not sys.argv[1:]:
        sys.exit(iniciar_coletores())
    else:
        sys.exit("Uso: python Coleta_metricas.py [--geral | --cpu | --relatorio-estresse]")
