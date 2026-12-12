# Plano de resposta a incidentes de segurança

> **Situação: RASCUNHO.** Só passa a valer quando o responsável preencher e assinar a seção 8.

## 1. Para que serve
Define o que fazer quando houver suspeita de acesso indevido, vazamento, perda ou alteração de
dados da empresa, dos clientes ou dos marketplaces (inclusive informações obtidas da Amazon).

## 2. O que é um incidente
- Senha, chave ou token exposto, perdido ou usado por outra pessoa.
- Acesso estranho ao painel, ao servidor, ao e-mail ou às contas de venda.
- Vírus ou programa malicioso no servidor ou em computador usado no trabalho.
- Dados de pedidos ou de clientes vistos, copiados ou apagados por quem não deveria.
- Computador ou celular de trabalho perdido ou roubado.

Na dúvida, trate como incidente.

## 3. Funções
| Função | Quem | O que faz |
|---|---|---|
| Responsável pelo incidente | _preencher_ | Decide, coordena e envia as notificações |
| Responsável técnico | _preencher_ | Contém, investiga e recupera os sistemas |
| Substituto | _preencher_ | Assume se os outros não responderem em 2 horas |

Uma pessoa pode acumular funções, desde que isso esteja escrito aqui.

## 4. Passo a passo
1. **Registrar (na hora).** Anotar data e hora da detecção, quem percebeu e o que foi visto. O prazo
   de 24 horas conta daqui.
2. **Conter (até 1 hora).** Trocar senhas e revogar chaves afetadas; encerrar sessões; isolar o
   sistema ou computador. Não apagar registros (logs): eles são a prova.
3. **Avaliar (até 12 horas).** Que dados foram afetados? De quais canais? De quantas pessoas?
4. **Notificar (até 24 horas da detecção).** Ver seção 5.
5. **Corrigir e recuperar.** Eliminar a causa, restaurar do backup se preciso e testar antes de voltar.
6. **Aprender (até 15 dias).** Escrever causa, impacto, correção e o que muda para não repetir.

## 5. Quem avisar
| Quando | Avisar | Prazo |
|---|---|---|
| Envolve informações da Amazon | **security@amazon.com** | **Até 24 horas da detecção**, mesmo sem a investigação concluída |
| Envolve dados de outro marketplace | Suporte oficial do canal | Conforme as regras do canal |
| Dados pessoais com risco relevante | ANPD e as pessoas afetadas | Prazo legal vigente, a confirmar com apoio jurídico |

Modelo de aviso à Amazon:

> Subject: Security incident notification
>
> We are reporting a security incident involving Amazon Information.
> Detected at (date, time, time zone):
> What happened:
> Amazon Information affected:
> Actions taken so far:
> Next steps and expected date of the next update:
> Contact (name, e-mail, phone):

## 6. Registro de incidentes
Guardar cada incidente em local de acesso restrito, fora deste repositório: datas, dados afetados,
ações, notificações enviadas e conclusão.

## 7. Revisão
Revisar **a cada 6 meses** e depois de qualquer incidente ou mudança importante nos sistemas.

| Data | Quem revisou | O que mudou | Próxima revisão |
|---|---|---|---|
| _preencher_ | _preencher_ | Primeira versão | _preencher (6 meses depois)_ |

## 8. Aprovação
Li este plano e ele passa a valer na empresa a partir desta data.

Nome: ______________________  Data: ____/____/______  Assinatura: ______________________
