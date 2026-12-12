#include "schedule.hpp"

#include <cctype>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>

#include "logger.hpp"

using json = nlohmann::json;

static const int MINUTES_PER_DAY = 24 * 60;
static const int MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY;
static const uint8_t ALL_DAYS = 0x7F;
static const char *const DAY_NAMES[] = { "mon", "tue", "wed", "thu", "fri", "sat", "sun" };

static int parse_hhmm(const std::string &text) {
   auto digit = [&](size_t i) { return std::isdigit(static_cast<unsigned char>(text[i])) != 0; };
   bool is_hh_mm = text.size() == 5 && digit(0) && digit(1) && text[2] == ':' && digit(3) && digit(4);
   int hours = is_hh_mm ? (text[0] - '0') * 10 + (text[1] - '0') : -1;
   int minutes = is_hh_mm ? (text[3] - '0') * 10 + (text[4] - '0') : -1;
   if (!is_hh_mm || hours > 23 || minutes > 59)
      throw std::invalid_argument("schedule: bad \"at\": \"" + text + "\", expected \"HH:MM\" like \"07:05\"");
   return hours * 60 + minutes;
}

static int day_index(const std::string &name) {
   for (int i = 0; i < 7; i++) {
      if (name == DAY_NAMES[i])
         return i;
   }
   throw std::invalid_argument("schedule: bad day \"" + name + "\", expected mon..sun");
}

static std::string lowercase_without_spaces(const std::string &text) {
   std::string result;
   for (unsigned char c : text) {
      if (!std::isspace(c))
         result += static_cast<char>(std::tolower(c));
   }
   return result;
}

static uint8_t parse_days(const std::string &original_text) {
   std::string text = lowercase_without_spaces(original_text);
   if (text == "*")
      return ALL_DAYS;
   uint8_t mask = 0;
   std::istringstream in(text);
   std::string range;
   while (std::getline(in, range, ',')) {
      size_t dash = range.find('-');
      int first = day_index(range.substr(0, dash));
      int last = dash == std::string::npos ? first : day_index(range.substr(dash + 1));
      if (last < first)
         throw std::invalid_argument("schedule: bad day range \"" + range + "\", use mon-fri, not fri-mon");
      for (int day = first; day <= last; day++)
         mask |= static_cast<uint8_t>(1u << day);
   }
   if (mask == 0)
      throw std::invalid_argument("schedule: \"days\" is empty, use \"*\" for every day");
   return mask;
}

static std::string string_field(const json &point, const char *name) {
   const json &field = point.at(name);
   if (!field.is_string())
      throw std::invalid_argument(std::string("schedule: \"") + name + "\" must be a string like \"mon-fri\" or \"07:00\", got " +
                                  field.dump());
   return field.get<std::string>();
}

static SchedulePoint parse_schedule_point(const json &point) {
   if (!point.is_object() || !point.contains("at") || !point.contains("value") || point["value"].is_null())
      throw std::invalid_argument("schedule: every point needs \"at\" and a non-null \"value\": " + point.dump());
   SchedulePoint result;
   result.minute_of_day = parse_hhmm(string_field(point, "at"));
   result.days_mask = point.contains("days") ? parse_days(string_field(point, "days")) : ALL_DAYS;
   result.value = point["value"];
   return result;
}

std::vector<SchedulePoint> parse_schedule(const json &schedule, const std::string &owner) {
   if (!schedule.is_array())
      throw std::invalid_argument(owner + ": \"schedule\" must be a list [ {...}, {...} ]");
   std::vector<SchedulePoint> points;
   for (const auto &point : schedule) {
      try {
         points.push_back(parse_schedule_point(point));
      } catch (const std::exception &e) {
         throw std::invalid_argument(owner + ": " + e.what());
      }
   }
   return points;
}

static std::optional<std::tm> local_now() {
   std::time_t now = std::time(nullptr);
   std::tm local{};
#ifdef _WIN32
   bool converted = now != static_cast<std::time_t>(-1) && localtime_s(&local, &now) == 0;
#else
   bool converted = now != static_cast<std::time_t>(-1) && localtime_r(&now, &local) != nullptr;
#endif
   if (!converted)
      return std::nullopt;
   return local;
}

json scheduled_value(const Space &space, const std::tm &now) {
   int monday_based_day = (now.tm_wday + 6) % 7;
   int now_minute_of_week = monday_based_day * MINUTES_PER_DAY + now.tm_hour * 60 + now.tm_min;
   const SchedulePoint *newest = nullptr;
   int newest_age = MINUTES_PER_WEEK;
   for (const auto &point : space.schedule) {
      for (int day = 0; day < 7; day++) {
         if (!(point.days_mask & (1u << day)))
            continue;
         int point_minute_of_week = day * MINUTES_PER_DAY + point.minute_of_day;
         int age = ((now_minute_of_week - point_minute_of_week) % MINUTES_PER_WEEK + MINUTES_PER_WEEK) % MINUTES_PER_WEEK;
         bool later_in_list_wins_same_minute = age <= newest_age;
         if (later_in_list_wins_same_minute) {
            newest_age = age;
            newest = &point;
         }
      }
   }
   return newest ? newest->value : space.value;
}

json scheduled_value(const Space &space) {
   if (space.schedule.empty())
      return space.value;
   auto now = local_now();
   if (!now) {
      Logger::error("can't read local time, scheduled write of ", space.var_name, " skipped");
      return json();
   }
   return scheduled_value(space, *now);
}
