//+------------------------------------------------------------------+
//| Pip Dominion AI - read-only MT5 demo connector                    |
//| Sends account, broker XAUUSD.p quote and mapped XAUUSD positions. |
//| No order functions are present. Trading cannot be enabled here.   |
//+------------------------------------------------------------------+
#property strict
#property version   "1.00"
#property description "Pip Dominion AI read-only PU Prime demo connector"

input string InpBackendURL = "https://pip-dominion-ai-backend.onrender.com";
input string InpAgentToken = "PASTE_THE_PRIVATE_MT5_AGENT_TOKEN_HERE";
input string InpSymbol = "XAUUSD.p";
input int    InpPollSeconds = 5;

string JsonEscape(const string value)
{
   string out = value;
   StringReplace(out, "\\", "\\\\");
   StringReplace(out, "\"", "\\\"");
   StringReplace(out, "\r", "");
   StringReplace(out, "\n", "");
   return out;
}

bool IsExpectedDemo()
{
   string server = AccountInfoString(ACCOUNT_SERVER);
   long mode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   return (server == "PUPrime-Demo" && mode == ACCOUNT_TRADE_MODE_DEMO);
}

bool SendSnapshot()
{
   if(!IsExpectedDemo())
   {
      Print("Pip Dominion: blocked. Only PUPrime-Demo is accepted.");
      return false;
   }

   if(!SymbolSelect(InpSymbol, true))
   {
      Print("Pip Dominion: ", InpSymbol, " is not available in Market Watch.");
      return false;
   }

   MqlTick tick;
   if(!SymbolInfoTick(InpSymbol, tick) || tick.bid <= 0 || tick.ask <= 0 || tick.ask < tick.bid)
   {
      Print("Pip Dominion: waiting for a valid ", InpSymbol, " broker tick.");
      return false;
   }

   string server = JsonEscape(AccountInfoString(ACCOUNT_SERVER));
   string currency = JsonEscape(AccountInfoString(ACCOUNT_CURRENCY));
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double equity = AccountInfoDouble(ACCOUNT_EQUITY);
   double margin = AccountInfoDouble(ACCOUNT_MARGIN);
   double freeMargin = AccountInfoDouble(ACCOUNT_MARGIN_FREE);
   long leverage = AccountInfoInteger(ACCOUNT_LEVERAGE);
   int digits = (int)SymbolInfoInteger(InpSymbol, SYMBOL_DIGITS);

   string positionsJson = "[";
   int count = 0;
   int total = PositionsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0)
         continue;

      string symbol = PositionGetString(POSITION_SYMBOL);
      if(symbol != InpSymbol)
      {
         Print("Pip Dominion: snapshot blocked because a position outside ", InpSymbol, " is open.");
         return false;
      }

      if(count > 0)
         positionsJson += ",";

      long type = PositionGetInteger(POSITION_TYPE);
      string side = (type == POSITION_TYPE_BUY ? "BUY" : "SELL");
      positionsJson += StringFormat(
         "{\"ticket\":\"%I64u\",\"symbol\":\"XAUUSD\",\"broker_symbol\":\"%s\",\"type\":%d,\"side\":\"%s\",\"volume\":%.2f,\"price_open\":%s,\"price_current\":%s,\"sl\":%s,\"tp\":%s,\"profit\":%s}",
         ticket, JsonEscape(symbol), (int)type, side,
         PositionGetDouble(POSITION_VOLUME),
         DoubleToString(PositionGetDouble(POSITION_PRICE_OPEN), digits),
         DoubleToString(PositionGetDouble(POSITION_PRICE_CURRENT), digits),
         DoubleToString(PositionGetDouble(POSITION_SL), digits),
         DoubleToString(PositionGetDouble(POSITION_TP), digits),
         DoubleToString(PositionGetDouble(POSITION_PROFIT), 2)
      );
      count++;
   }
   positionsJson += "]";

   if(count > 5)
   {
      Print("Pip Dominion: safety block. More than five XAUUSD positions detected.");
      return false;
   }

   string payload = StringFormat(
      "{\"account\":{\"login\":\"%I64d\",\"server\":\"%s\",\"currency\":\"%s\",\"balance\":%s,\"equity\":%s,\"margin\":%s,\"free_margin\":%s,\"leverage\":%I64d,\"trade_allowed\":%s,\"demo\":true},"
      "\"quote\":{\"symbol\":\"XAUUSD\",\"bid\":%s,\"ask\":%s,\"time_msc\":%I64d},"
      "\"positions\":%s}",
      login, server, currency,
      DoubleToString(balance, 2), DoubleToString(equity, 2),
      DoubleToString(margin, 2), DoubleToString(freeMargin, 2),
      leverage, (AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) ? "true" : "false"),
      DoubleToString(tick.bid, digits), DoubleToString(tick.ask, digits),
      (long)tick.time_msc, positionsJson
   );

   uchar data[];
   int copied = StringToCharArray(payload, data, 0, WHOLE_ARRAY, CP_UTF8);
   if(copied <= 1)
      return false;
   ArrayResize(data, copied - 1);

   uchar response[];
   string responseHeaders;
   string headers = "Content-Type: application/json\r\nAuthorization: Bearer " + InpAgentToken + "\r\n";
   string url = InpBackendURL + "/api/mt5/agent/snapshot";
   ResetLastError();
   int status = WebRequest("POST", url, headers, 8000, data, response, responseHeaders);

   if(status == 200)
   {
      Print("Pip Dominion: demo snapshot delivered. XAUUSD bid=", DoubleToString(tick.bid, digits),
            " ask=", DoubleToString(tick.ask, digits), " positions=", count);
      return true;
   }

   if(status == -1)
   {
      int errorCode = GetLastError();
      if(errorCode == 4014)
         Print("Pip Dominion: WebRequest is not permitted in this execution context. Check the diagnostics above: program_type must be 1 (Expert Advisor), strategy_tester must be false, and this terminal instance must allow the backend host.");
      else
         Print("Pip Dominion: WebRequest failed. Error=", errorCode, ". Check terminal connectivity and backend host.");
   }
   else
      Print("Pip Dominion: backend rejected snapshot. HTTP=", status, " response=", CharArrayToString(response));
   return false;
}

int OnInit()
{
   if(StringLen(InpAgentToken) < 24 || InpAgentToken == "PASTE_THE_PRIVATE_MT5_AGENT_TOKEN_HERE")
   {
      Print("Pip Dominion: set the private connector token in EA inputs before starting.");
      return INIT_PARAMETERS_INCORRECT;
   }

   if(!IsExpectedDemo())
   {
      Print("Pip Dominion: safety check failed. Sign in to PUPrime-Demo only.");
      return INIT_FAILED;
   }

   if(!SymbolSelect(InpSymbol, true))
   {
      Print("Pip Dominion: ", InpSymbol, " symbol selection failed.");
      return INIT_FAILED;
   }

   int programType = (int)MQLInfoInteger(MQL_PROGRAM_TYPE);
   bool isTester = (bool)MQLInfoInteger(MQL_TESTER);
   PrintFormat("Pip Dominion diagnostics: program_type=%d (PROGRAM_EXPERT=1), strategy_tester=%s, backend=%s",
               programType, (isTester ? "true" : "false"), InpBackendURL);
   if(programType != PROGRAM_EXPERT || isTester)
   {
      Print("Pip Dominion: WebRequest requires this file to run as a normal Expert Advisor on a live chart, not as an indicator or in Strategy Tester.");
      return INIT_FAILED;
   }

   EventSetTimer(MathMax(2, InpPollSeconds));
   Print("Pip Dominion read-only connector started. Trading functions are not included.");
   SendSnapshot();
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
}

void OnTimer()
{
   SendSnapshot();
}

void OnTick()
{
   // Timer-driven reporting keeps the dashboard updates independent of chart ticks.
}
