#pragma once

#include <cstdint>
#include <nlohmann/json.hpp>
#include <string>
#include <vector>

struct SchedulePoint {
   uint8_t days_mask = 0;
   int minute_of_day = 0;
   nlohmann::json value;
};

inline bool operator==(const SchedulePoint &a, const SchedulePoint &b) {
   return a.days_mask == b.days_mask && a.minute_of_day == b.minute_of_day && a.value.dump() == b.value.dump();
}

struct Space {
   std::string var_name;
   std::string function;
   nlohmann::json value;
   std::vector<SchedulePoint> schedule;
   double interval_sec = 0.0;
};

struct Device {
   int mdb_address = 0;
   std::string device_name;
   std::vector<Space> spaces;
};

struct Description {
   std::vector<Device> devices;
};

bool load_description(const std::string &file_path, Description &desc);
bool descriptions_equal(const Description &a, const Description &b);
