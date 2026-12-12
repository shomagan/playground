#include "device_updater.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <fstream>
#include <iomanip>
#include <nlohmann/json.hpp>
#include <optional>
#include <sstream>

#include "http_client.hpp"
#include "logger.hpp"
#include "schedule.hpp"

using json = nlohmann::json;

static const std::string LOG_DIR = "data_log";
static const std::string HTTP_PATH = "/get_json.cgi";
static const int HTTP_PORT = 80;
static const double FLOAT_REL_TOL = 1e-7;
static const double FLOAT_ABS_TOL = 1e-6;

static std::optional<json> to_number(const json &v) {
   if (v.is_string()) {
      const bool allow_exceptions = false;
      json parsed = json::parse(v.get<std::string>(), nullptr, allow_exceptions);
      return parsed.is_number() ? std::optional<json>(parsed) : std::nullopt;
   }
   if (v.is_number())
      return v;
   return std::nullopt;
}

static bool is_negative_int(const json &v) {
   return v.is_number_integer() && !v.is_number_unsigned() && v.get<int64_t>() < 0;
}

static bool same_integer(const json &a, const json &b) {
   if (is_negative_int(a) || is_negative_int(b))
      return is_negative_int(a) && is_negative_int(b) && a.get<int64_t>() == b.get<int64_t>();
   return a.get<uint64_t>() == b.get<uint64_t>();
}

static bool same_value(const json &device_value, const json &file_value) {
   auto a = to_number(device_value);
   auto b = to_number(file_value);
   if (!a || !b)
      return device_value == file_value;
   if (a->is_number_integer() && b->is_number_integer())
      return same_integer(*a, *b);
   double x = a->get<double>();
   double y = b->get<double>();
   return std::abs(x - y) <= std::max(FLOAT_REL_TOL * std::max(std::abs(x), std::abs(y)), FLOAT_ABS_TOL);
}

static std::optional<std::string> read_last_line(const std::string &file_name) {
   std::ifstream in(file_name, std::ios::binary);
   if (!in.is_open())
      return std::nullopt;

   in.seekg(0, std::ios::end);
   std::streamoff size = in.tellg();
   if (size == 0)
      return std::nullopt;

   std::streamoff chunk = std::min<std::streamoff>(size, 4096);
   std::string buf(static_cast<size_t>(chunk), '\0');
   in.seekg(size - chunk);
   in.read(buf.data(), chunk);

   while (!buf.empty() && buf.back() == '\n')
      buf.pop_back();

   size_t last_nl = buf.find_last_of('\n');
   return last_nl == std::string::npos ? buf : buf.substr(last_nl + 1);
}

static std::optional<json> send_request(const std::string &address, const std::string &payload) {
   auto body = http_get(address, HTTP_PORT, HTTP_PATH, payload);
   if (!body)
      return std::nullopt;
   try {
      return json::parse(*body);
   } catch (...) {
      Logger::error("Failed to parse HTTP response: ", *body);
      return std::nullopt;
   }
}

static void handle_write(const std::string &address, const Space &space) {
   json wanted = scheduled_value(space);
   if (wanted.is_null())
      return;
   std::string read_req = R"({"request":"regs","reg_num":1,"get_type":"only_value","name":")" + space.var_name + R"("})";
   auto result = send_request(address, read_req);
   Logger::debug("read result - ", result ? result->dump() : "null");

   if (!result || !result->contains("value"))
      return;

   if (!same_value((*result)["value"], wanted)) {
      Logger::info("write ", address, " ", space.var_name, ": ", (*result)["value"].dump(), " -> ", wanted.dump());
      std::ostringstream wr;
      wr << R"({"request":"regs_set","reg_num":1,"name":")" << space.var_name << R"(","value":)" << wanted.dump() << "}";
      auto wr_result = send_request(address, wr.str());
      Logger::debug("write result - ", wr_result ? wr_result->dump() : "null");
   }
}
static void add_line(const std::string &file_name, const json &result) {
   double now = std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
   auto tp = std::chrono::system_clock::now();
   std::time_t now_c = std::chrono::system_clock::to_time_t(tp);
   std::tm* local = std::localtime(&now_c);
   int year   = local->tm_year + 1900; // Years since 1900
   int month  = local->tm_mon + 1;     // Months 0-11 -> 1-12
   int day    = local->tm_mday;
   int hours  = local->tm_hour;
   int mins   = local->tm_min;
   int secs   = local->tm_sec;
   std::ofstream out(file_name, std::ios::app);
   
   out << std::fixed << std::setprecision(3) << now << "; " << result["value"] << "; " << year << "-" << month << "-" << day << " "
            << hours << ":" << mins << ":" << secs << "\n";
}
static void handle_read(const std::string &address, const Device &device, const Space &space) {
   std::string file_name =
      LOG_DIR + "/" + device.device_name + "_" + std::to_string(device.mdb_address) + "_" + space.var_name + ".csv";

   bool update = true;
   if (auto last_line = read_last_line(file_name)) {
      size_t sep = last_line->find(';');
      if (sep != std::string::npos) {
         try {
            double last_time = std::stod(last_line->substr(0, sep));
            double now = std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
            Logger::debug("last_time - ", last_time);
            if (std::abs(now - last_time) <= space.interval_sec){
               update = false;
            }
         } catch (...) {
         }
      }
   }

   if (!update){
      return;
   }

   std::string req = R"({"request":"regs","reg_num":1,"get_type":"only_value","name":")" + space.var_name + R"("})";
   auto result = send_request(address, req);
   Logger::debug("read result - ", result ? result->dump() : "null");

   if (result && result->contains("value")) {
      add_line(file_name, *result);
   }
}

void update_vars(const std::string &address, const Device &device) {
   for (const auto &space : device.spaces) {
      if (space.function.empty() || space.var_name.empty()){
         continue;
      }
      if (space.function == "write") {
         handle_write(address, space);
      } else if (space.function == "read") {
         handle_read(address, device, space);
      }
   }
}
