import React, { useState, useEffect } from "react";
import { BrowserRouter as Router, Route, Routes } from "react-router-dom";
import Login from "./components/Login";
import Register from "./components/Register";
import StaffHome from "./components/StaffHome";
import AllRequests from "./components/AllRequests";
import "bootstrap/dist/css/bootstrap.min.css";
import AdminPage from "./components/AdminPage";
import HodHome from "./components/HodHome";
import Security from "./components/Security";
import PrincipalRequests from "./components/PrincipalRequests";
import ProtectedRoute from "./components/ProtectedRoute";
import Unauthorized from "./components/Unauthorized";

function App() {
  const [user, setUser] = useState(null); // Handle user state (staff details)

  // 🔒 Restore user session from localStorage on app load
  useEffect(() => {
    const storedUser = localStorage.getItem("user");
    if (storedUser) {
      try {
        setUser(JSON.parse(storedUser));
      } catch (error) {
        console.error("Failed to restore user session:", error);
      }
    }
  }, []);

  // We need to use location/navigation hooks which must be inside Router
  // Create an inner component to render routes and the logout button
  function AppRoutes() {
    return (
      <Routes>
        {/* Public Routes */}
        <Route path="/" element={<Login setUser={setUser} />} />
        <Route path="/register" element={<Register />} />
        <Route path="/unauthorized" element={<Unauthorized />} />
        
        {/* Protected Routes - Only accessible with authentication */}
        <Route path="/home" element={<ProtectedRoute element={<StaffHome user={user} />} user={user} />} />
        <Route path="/all-requests" element={<ProtectedRoute element={<AllRequests user={user} />} user={user} allowedRoles={["ao"]} />} />
        <Route path="/admin/*" element={<ProtectedRoute element={<AdminPage />} user={user} allowedRoles={["admin"]} />} />
        <Route path="/hod-home" element={<ProtectedRoute element={<HodHome user={user} />} user={user} allowedRoles={["hod"]} />} />
        <Route path="/security" element={<ProtectedRoute element={<Security />} user={user} allowedRoles={["security"]} />} />
        <Route path="/principal-home" element={<ProtectedRoute element={<PrincipalRequests />} user={user} allowedRoles={["principal", "director"]} />} />
      </Routes>
    );
  }

  return (
    <Router>
      <AppRoutes />
    </Router>
  );
}

export default App;
